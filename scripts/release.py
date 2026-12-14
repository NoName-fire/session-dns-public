#!/usr/bin/env python3
"""Build and install fixed session-dns releases with standard-library Python."""

import argparse
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

try:
    import fcntl
except ImportError:  # Windows: see releases_lock
    fcntl = None


REPO = Path(__file__).resolve().parents[1]
ENTRY = "bin/session-dns"
PACKAGE = "src/session_dns"
LICENSE = "LICENSE"
METADATA = "release.json"
RECEIPT = "install.json"
SHA_PREFIX_LENGTH = 12
REGULAR_MODE = 0o644
EXECUTABLE_MODE = 0o755
# Windows keeps no POSIX modes (stat reports 0o666 or 0o444, and 0o777 for directories): they are not checked there.
WINDOWS = os.name == "nt"
# How long an installer on Windows waits for another to finish.
LOCK_WAIT = 300


class ReleaseError(Exception):
    pass


@dataclass(frozen=True)
class ReleaseFile:
    data: bytes
    mode: int = REGULAR_MODE


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def validate_version(version):
    if not re.fullmatch(r"[0-9][A-Za-z0-9._-]{0,63}", version):
        raise ReleaseError("version must start with a digit and use up to 64 letters, digits, dots, underscores, or hyphens")


def validate_revision(revision):
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise ReleaseError("revision must be a full lowercase Git commit hash")


def expected_mode(name):
    if name == ENTRY:
        return EXECUTABLE_MODE
    if name in (LICENSE, METADATA) or name.startswith(PACKAGE + "/"):
        return REGULAR_MODE
    raise ReleaseError(f"unexpected release file {name!r}")


def validate_layout(files):
    for required in (ENTRY, METADATA, f"{PACKAGE}/__init__.py"):
        if required not in files:
            raise ReleaseError(f"release is missing {required}")

    spelled_paths = {}
    for name, file in files.items():
        parts = name.split("/")
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in parts):
            raise ReleaseError(f"unsafe release path {name!r}")
        if file.mode != expected_mode(name):
            raise ReleaseError(f"unexpected mode for {name}")

        path = PurePosixPath(name)
        for parent in path.parents:
            if parent.as_posix() in files:
                raise ReleaseError(f"release file also used as a directory: {parent}")
        for node in (path, *path.parents):
            spelling = node.as_posix()
            previous = spelled_paths.setdefault(spelling.lower(), spelling)
            if previous != spelling:
                raise ReleaseError(f"release paths differ only in case: {previous}, {spelling}")


def git(*args):
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(REPO), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise ReleaseError(result.stderr.decode("utf-8", errors="replace").strip() or "Git command failed")
    return result.stdout


def build_release(version, revision, output):
    validate_version(version)
    revision = git("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode("ascii").strip()
    validate_revision(revision)
    metadata = {"version": version, "revision": revision}
    files = {METADATA: ReleaseFile(json_bytes(metadata))}
    tree = git("ls-tree", "-r", "-z", revision, "--", LICENSE, ENTRY, f"{PACKAGE}/")
    for record in filter(None, tree.split(b"\0")):
        header, path = record.split(b"\t", 1)
        mode, kind, object_id = header.decode("ascii").split()
        name = path.decode("utf-8")
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ReleaseError(f"release source must be a regular file: {name!r}")
        files[name] = ReleaseFile(git("cat-file", "blob", object_id), int(mode, 8) & 0o777)
    if LICENSE not in files:
        raise ReleaseError(f"release source is missing {LICENSE}")
    validate_layout(files)

    archive_data = io.BytesIO()
    with tarfile.open(fileobj=archive_data, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, file in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.mode = file.mode
            member.size = len(file.data)
            archive.addfile(member, io.BytesIO(file.data))
    data = archive_data.getvalue()

    # Publish the completed archive in one rename next to the requested output.
    with tempfile.TemporaryDirectory(prefix=".session-dns-build-", dir=output.parent) as scratch:
        staged = Path(scratch) / "archive.tar"
        staged.write_bytes(data)
        staged.replace(output)
    return {**metadata, "sha256": hashlib.sha256(data).hexdigest()}


def read_release(archive_path, release):
    data = archive_path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != release["sha256"]:
        raise ReleaseError(f"archive SHA-256 mismatch: expected {release['sha256']}, got {digest}")

    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            if member.type != tarfile.REGTYPE or member.issparse():
                raise ReleaseError(f"archive member must be a regular file: {member.name!r}")
            if member.name in files:
                raise ReleaseError(f"duplicate archive member {member.name!r}")
            with archive.extractfile(member) as source:
                files[member.name] = ReleaseFile(source.read(), member.mode)
    validate_layout(files)
    metadata = {"version": release["version"], "revision": release["revision"]}
    if files[METADATA].data != json_bytes(metadata):
        raise ReleaseError("archive metadata differs from the expected version or Git revision")
    return files


def write_release(root, files):
    for name, file in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file.data)
        path.chmod(file.mode)
    directories = {root / parent for name in files for parent in PurePosixPath(name).parents}
    for directory in directories:
        directory.chmod(EXECUTABLE_MODE)


def verify_contents(root, files):
    directories = {parent.as_posix() for name in files for parent in PurePosixPath(name).parents}
    pending = [root]
    found = set()
    while pending:
        path = pending.pop()
        name = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if name in directories and stat.S_ISDIR(mode):
            if not WINDOWS and stat.S_IMODE(mode) != EXECUTABLE_MODE:
                raise ReleaseError(f"unexpected directory mode in installed release: {path}")
            pending.extend(path.iterdir())
        elif name in files and stat.S_ISREG(mode):
            expected = files[name]
            if (not WINDOWS and stat.S_IMODE(mode) != expected.mode) or path.read_bytes() != expected.data:
                raise ReleaseError(f"installed file differs from the archive or receipt: {path}")
        else:
            raise ReleaseError(f"unexpected entry or file type in installed release: {path}")
        found.add(name)
    missing = (set(files) | directories) - found
    if missing:
        raise ReleaseError(f"installed release is missing {', '.join(sorted(missing))}: {root}")


def smoke_test(root, python):
    # On Windows the interpreter reads and writes UTF-8 whatever the code page, as the installed entry runs it,
    # and an interpreter that cannot start is the same error as one too old. POSIX keeps its text pipes and lets
    # that OSError through.
    utf8 = ["-X", "utf8"] if WINDOWS else []
    text = {"encoding": "utf-8", "errors": "replace"} if WINDOWS else {"text": True}
    version_check = "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"
    try:
        version = subprocess.run(
            [str(python), *utf8, "-I", "-B", "-c", version_check],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **text, timeout=30, check=False,
        )
    except OSError as exc:
        if not WINDOWS:
            raise
        raise ReleaseError(f"interpreter must run Python 3.9+: {python}\n{exc}") from exc
    if version.returncode:
        raise ReleaseError(f"interpreter must run Python 3.9+: {python}\n{version.stderr.strip()}")
    help_result = subprocess.run(
        [str(python), *utf8, "-I", "-B", str(root / ENTRY), "--help"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **text, timeout=30, check=False,
    )
    if help_result.returncode or not help_result.stdout.startswith("usage: session-dns "):
        raise ReleaseError(f"session-dns --help failed with {python}\n{help_result.stderr.strip()}")


def check_installed(root, files, python):
    verify_contents(root, files)
    smoke_test(root, python)
    verify_contents(root, files)


def install_or_verify(archive, version, revision, sha256, python, prefix, *, install):
    validate_version(version)
    validate_revision(revision)
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ReleaseError("--sha256 must be a full lowercase SHA-256 digest")
    if not prefix.is_absolute():
        raise ReleaseError("--prefix must be an absolute path")
    if not python.is_absolute():
        raise ReleaseError("--python must be an absolute path to a Python 3.9+ interpreter")

    release = {"version": version, "revision": revision, "sha256": sha256}
    files = read_release(archive, release)
    # The receipt is derived from the verified archive identity.
    files[RECEIPT] = ReleaseFile(json_bytes({"release": release}))
    releases = prefix / "releases"
    root = releases / f"{version}-{sha256[:SHA_PREFIX_LENGTH]}"

    if install:
        releases.mkdir(parents=True, exist_ok=True)
    if not stat.S_ISDIR(releases.lstat().st_mode):
        raise ReleaseError(f"expected a release directory at {releases}")
    with releases_lock(releases, install):
        if os.path.lexists(root) or not install:
            check_installed(root, files, python)
        else:
            with tempfile.TemporaryDirectory(prefix=".session-dns-install-", dir=releases) as scratch:
                staged = Path(scratch) / "release"
                staged.mkdir()
                write_release(staged, files)
                check_installed(staged, files, python)
                staged.rename(root)
    return {"path": str(root), "release": release}


@contextmanager
def releases_lock(releases, exclusive):
    """Serialize installers without adding a lockfile to the release tree: a lock on the releases directory.
    Windows locks no directory and has no shared msvcrt lock: there an exclusive lock on .releases.lock beside
    it, so the releases directory holds releases only."""
    if not WINDOWS:
        directory_fd = os.open(releases, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        finally:
            os.close(directory_fd)
        return
    import msvcrt
    lock_path = releases.parent / ".releases.lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ReleaseError(f"another installer holds {lock_path}") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(lock_fd)


def main(argv=None):
    if WINDOWS:
        # Errors carry Windows' own messages, in the user's language: callers read them as UTF-8.
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="build a reproducible tar archive from a Git commit")
    build.add_argument("--revision", default="HEAD", help="Git commit or ref (default: HEAD)")
    build.add_argument("--version", default="0.1.0")
    build.add_argument("--output", type=Path, required=True)

    for name, description in (
        ("install", "install an archive or re-verify an existing release"),
        ("verify", "verify an installed release against its archive and run --help"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("--archive", type=Path, required=True)
        command.add_argument("--version", required=True)
        command.add_argument("--revision", required=True, help="full Git commit hash")
        command.add_argument("--sha256", required=True, help="expected full archive digest")
        command.add_argument("--python", type=Path, required=True, help="absolute Python 3.9+ interpreter path")
        command.add_argument("--prefix", type=Path, required=True, help="absolute installation prefix")

    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build_release(args.version, args.revision, args.output)
        else:
            result = install_or_verify(
                args.archive, args.version, args.revision, args.sha256, args.python, args.prefix,
                install=args.command == "install",
            )
    except (OSError, ValueError, ReleaseError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"session-dns release: {exc}", file=sys.stderr)
        return 1

    print(json_bytes(result).decode("utf-8"), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
