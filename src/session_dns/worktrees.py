"""spawn --worktree: a git worktree for one member, on a branch of its own.

The default place is a sibling of the repository's main working tree, <repository>.worktrees/<room>-<alias>;
SESSION_DNS_WORKTREE_ROOT names another parent folder, and an explicit path wins. The branch is <room>/<alias>,
made from base (default: HEAD of the repository at the spawn folder). Nothing here removes a worktree that has
changes, a folder it did not make or a branch it did not make.
"""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import time

from . import portable, scope
from .models import Error


TIMEOUT = 60
# How long a spawn waits for another one making a worktree in the same repository.
LOCK_WAIT = 600
ROOT_VARIABLE = "SESSION_DNS_WORKTREE_ROOT"


def _git(args, cwd):
    """(status, stdout, stderr) of one git command in cwd."""
    try:
        done = subprocess.run(portable.argv(["git", "-C", str(cwd), *args]), stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", timeout=TIMEOUT, check=False)
    except subprocess.TimeoutExpired as exc:
        raise Error("worktree_failed", f"git {args[0]} did not finish in {TIMEOUT} seconds.") from exc
    except OSError as exc:
        raise Error("worktree_failed", "Could not run git.") from exc
    return done.returncode, done.stdout, done.stderr.strip()


def _must(args, cwd, what):
    status, out, err = _git(args, cwd)
    if status:
        raise Error("worktree_failed", f"{what}: {err or f'git exited with status {status}'}")
    return out


def plan(directory, room, alias, path=None, base=None):
    """Where the worktree for room/alias goes and what it checks out, without changing anything.

    directory is the spawn folder; the session works in the same subfolder of the worktree."""
    status, out, _ = _git(["rev-parse", "--show-toplevel", "--show-prefix", "--git-common-dir"], directory)
    lines = out.splitlines() if status == 0 else []
    if len(lines) < 3 or not lines[0].strip():
        raise Error("not_a_repository", f"{directory} is not inside a git working tree; --worktree needs one.",
                    cwd=directory)
    top, prefix, common = lines[0].strip(), lines[1].strip(), lines[2].strip()
    common = os.path.realpath(os.path.join(directory, common))
    # The main working tree, also when the spawn folder is itself in a linked worktree. A repository whose git
    # folder is elsewhere (git init --separate-git-dir) does not record it: the spawn folder's tree stands in.
    main = os.path.dirname(common) if os.path.basename(common) == ".git" else top
    branch = f"{room}/{alias}"
    if _git(["check-ref-format", "--branch", branch], directory)[0]:
        raise Error("invalid_argument", f"{branch} is not a valid branch name.")
    if path is not None and path is not True:
        target = scope.normalize(path)
    else:
        parent = (os.environ.get(ROOT_VARIABLE) or "").strip() or f"{main}.worktrees"
        target = scope.normalize(os.path.join(os.path.expanduser(parent), f"{room}-{alias}"))
    if base is not None and (not isinstance(base, str) or not base.strip() or base.startswith("-")):
        raise Error("invalid_argument", "--base must name a commit, branch or tag.")
    return {"repository": scope.normalize(top), "common": common, "prefix": prefix, "path": target,
            "branch": branch, "base": base.strip() if base else "HEAD"}


def _worktrees(repository):
    """{real path: branch ref or None} of the repository's worktrees."""
    found, current = {}, None
    for line in _must(["worktree", "list", "--porcelain"], repository, "git worktree list").splitlines():
        if line.startswith("worktree "):
            current = os.path.realpath(line[len("worktree "):])
            found[current] = None
        elif line.startswith("branch ") and current is not None:
            found[current] = line[len("branch "):]
    return found


def _branch_tip(repository, ref):
    status, out, _ = _git(["rev-parse", "--verify", "--quiet", ref], repository)
    return out.strip() if status == 0 and out.strip() else None


def _is_checkout(target, common, ref):
    """Whether target really is a working tree of the repository whose git folder is common, on ref."""
    if os.path.islink(target) or not os.path.isdir(target):
        return False
    status, out, _ = _git(["rev-parse", "--show-toplevel", "--git-common-dir", "--symbolic-full-name", "HEAD"],
                          target)
    lines = [line.strip() for line in out.splitlines()] if status == 0 else []
    return (len(lines) >= 3 and os.path.realpath(lines[0]) == os.path.realpath(target)
            and os.path.realpath(os.path.join(target, lines[1])) == common and lines[2] == ref)


@contextmanager
def _repository_locked(locks, common):
    """Hold the lock of one repository (its common git folder) while git changes its worktrees. git is not safe
    for two `git worktree add` in one repository at once: one can read the other's half-made
    .git/worktrees/<name> and fail (cannot read .../commondir). The claim on a path does not cover this, since two
    members of one repository have two paths. The lock file sits in the locks folder beside the registry, never in
    the repository, and is named by what the git folder is (device and inode), not how its path is spelled: two
    spellings on a case-insensitive file system are one repository. flock serializes threads (each opens its own
    descriptor) and processes alike. Only this process holds it: git and what git starts do not inherit it."""
    folder = Path(locks)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(folder / f"repository-{_repository_key(common)}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                portable.flock(descriptor, portable.LOCK_EX | portable.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise Error("worktree_failed", f"Another spawn kept the worktrees of {common} locked for "
                                f"{LOCK_WAIT} seconds; spawn again when it has finished.") from exc
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def _repository_key(common):
    """The lock name of the repository whose common git folder is common."""
    try:
        status = os.stat(common)
    except OSError:
        # Not there (yet): its resolved path stands in.
        return hashlib.sha256(os.path.realpath(common).encode("utf-8")).hexdigest()[:40]
    return f"{status.st_dev}-{status.st_ino}"


@contextmanager
def _claimed(locks, target):
    """Hold the claim on one resolved worktree path, or refuse at once: two spawns that would make a worktree at
    the same place (two aliases can resolve to one default path) never interleave."""
    folder = Path(locks)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(os.path.realpath(target).encode("utf-8")).hexdigest()[:40]
    descriptor = os.open(folder / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            portable.flock(descriptor, portable.LOCK_EX | portable.LOCK_NB)
        except OSError as exc:
            raise Error("worktree_conflict", f"Another spawn is making a worktree at {target} now.",
                        path=target) from exc
        yield
    finally:
        os.close(descriptor)


def prepare(planned, locks):
    """Make or find the planned worktree, holding the claim on its path (locks: a folder for the claim files).
    Returns {path, branch, base, created, repository} plus the facts discard goes by: added (this call's
    git worktree add succeeded), directory_created (this call made the folder), branch_created (the branch did not
    exist and this call's add made it), base_commit, common (the repository's git folder, whose lock discard takes).

    A failed add removes nothing but the folder this call made, while it is still empty; the worktree or branch it
    may have left is named in the error (worktree_kept, branch_kept)."""
    repository, target, branch = planned["repository"], planned["path"], planned["branch"]
    ref = f"refs/heads/{branch}"
    result = {"path": target, "branch": branch, "base": planned["base"], "created": False,
              "repository": repository}
    # The claim on the path first, so a spawn for the same path is refused at once; then the repository's lock,
    # held from listing its worktrees to the add and what a failed add left.
    with _claimed(locks, target), _repository_locked(locks, planned["common"]):
        checked_out = _worktrees(repository)
        there = checked_out.get(os.path.realpath(target), False)
        if there is not False:
            if there != ref:
                raise Error("worktree_conflict", f"{target} is a worktree on {there or 'a detached HEAD'}, "
                            f"not on {branch}.", path=target)
            if not _is_checkout(target, planned["common"], ref):
                # git still lists a worktree that was moved, removed or replaced by another folder.
                raise Error("worktree_conflict", f"git lists {target} as the worktree of {branch}, but the folder "
                            f"there is not that checkout. If it was moved or deleted, run git -C {repository} "
                            "worktree prune and spawn again.", path=target)
            return result
        if os.path.lexists(target) and not (os.path.isdir(target) and not os.path.islink(target)
                                            and not os.listdir(target)):
            raise Error("worktree_conflict", f"{target} exists and is not a worktree of this repository on "
                        f"{branch}.", path=target)
        elsewhere = [path for path, head in checked_out.items() if head == ref]
        if elsewhere:
            raise Error("worktree_conflict", f"{branch} is checked out in {elsewhere[0]}. Give that path with "
                        "--worktree PATH to use it.", path=elsewhere[0])
        branch_existed = _branch_tip(repository, ref) is not None
        if branch_existed:
            # A branch left from an earlier member: attach it, with the commits it has.
            commit, argv = None, ["worktree", "add", target, branch]
        else:
            commit = _branch_tip(repository, f"{planned['base']}^{{commit}}")
            if not commit:
                raise Error("invalid_base", f"{planned['base']} does not name a commit in {repository}.")
            argv = ["worktree", "add", "-b", branch, target, commit]
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(target)
            made_folder = True
        except FileExistsError:
            # An empty folder that was there before: git checks out into it, and nothing ever removes it.
            made_folder = False
        try:
            status, _, err = _git(argv, repository)
        except Error as exc:
            # Cut off by the timeout: git may have made the worktree and the branch before it was stopped.
            status, err = None, exc.message
        if status != 0:
            left = _left_after_failed_add(target, branch, made_folder, branch_existed, repository)
            what = f"git worktree add {branch}" if branch_existed else f"git worktree add -b {branch}"
            raise Error("worktree_failed", f"{what}: {err or f'git exited with status {status}'}", path=target,
                        **left)
        return {**result, "created": True, "added": True, "directory_created": made_folder,
                "branch_created": not branch_existed, "common": planned["common"],
                **({"base_commit": commit} if commit else {})}


def _left_after_failed_add(target, branch, made_folder, branch_existed, repository):
    """What a failed git worktree add left. Only the folder this call made, still empty and no worktree, is
    removed; anything else is named for the error, never removed: another spawn or person may own it."""
    try:
        registered = os.path.realpath(target) in _worktrees(repository)
    except Error:
        registered = True
    left = {}
    if made_folder and not registered and os.path.isdir(target) and not os.path.islink(target):
        try:
            os.rmdir(target)  # Fails unless still empty.
        except OSError:
            pass
    if registered or (os.path.lexists(target) and (made_folder or not os.path.isdir(target) or os.listdir(target))):
        left["worktree_kept"] = target
    if not branch_existed and _branch_tip(repository, f"refs/heads/{branch}") is not None:
        left["branch_kept"] = branch
    return left


def directory(planned, prepared):
    """The folder the session works in: the spawn folder's place in the worktree, else the worktree's root.
    Refuses a folder that leaves the worktree (a link in the checkout pointing elsewhere)."""
    root = scope.normalize(prepared["path"])
    inside = os.path.join(root, planned["prefix"]) if planned["prefix"] else root
    if not os.path.isdir(inside):
        return root
    resolved = scope.normalize(inside)
    if not scope.within(resolved, root):
        raise Error("invalid_cwd", f"{planned['prefix'].rstrip('/')} in the worktree leads to {resolved}, outside "
                    f"the worktree {root}.", path=resolved)
    return resolved


def moved(paths, planned, prepared):
    """paths with each one inside the repository moved to the same place inside the worktree."""
    result = []
    for path in paths:
        relative = os.path.relpath(path, planned["repository"])
        inside = scope.within(path, planned["repository"])
        result.append(scope.normalize(os.path.join(prepared["path"], relative)) if inside else path)
    return list(dict.fromkeys(result))


def discard(prepared, locks):
    """After a spawn failed, while its reservation still holds the alias and nothing was started in the worktree:
    take back what this call completed and nothing else. The worktree goes only when this call's add made it in a
    folder this call made, and it holds nothing at all (ignored files count); the branch goes only when this call's
    add made it, and while its tip is still where it was made (git checks that as it deletes). Returns what was
    left, for the error."""
    if not prepared or not prepared.get("added"):
        return {}
    path, branch, repository = prepared["path"], prepared["branch"], prepared["repository"]
    left = {}
    with _claimed(locks, path), _repository_locked(locks, prepared["common"]):
        if not prepared.get("directory_created"):
            left["worktree_kept"] = path
        else:
            status, out, _ = _git(["status", "--porcelain", "--untracked-files=all", "--ignored"], path)
            if status or out.strip() or _git(["worktree", "remove", path], repository)[0]:
                left["worktree_kept"] = path
        if prepared.get("branch_created"):
            if left:
                # Still checked out there.
                left["branch_kept"] = branch
            elif _git(["update-ref", "-d", f"refs/heads/{branch}", prepared["base_commit"]], repository)[0]:
                left["branch_kept"] = branch
    return left


def kept(prepared):
    """What a spawn that may still come up keeps: the worktree and the branch this call made."""
    if not prepared or not prepared.get("added"):
        return {}
    return {"worktree_kept": prepared["path"],
            **({"branch_kept": prepared["branch"]} if prepared.get("branch_created") else {})}
