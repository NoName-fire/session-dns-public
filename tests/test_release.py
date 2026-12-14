import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "release.py"
VERSION = "0.1.0"
REVISION = "1" * 40
ENTRY = b"""\
import sys

if sys.argv[1:] == ["--help"]:
    print("usage: session-dns [-h] {whoami} ...")
    print("commands:\\n  whoami   Show caller identity")
else:
    sys.exit(2)
"""


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or REPO / "tmp")
        if not parent.is_dir() and parent == REPO / "tmp" and (REPO / ".tmp").is_dir():
            parent = REPO / ".tmp"
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="session-dns-release-test-", dir=parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.prefix = self.root / "install"
        self.archive = self.root / "release.tar"
        self.env = os.environ.copy()
        self.env["SESSION_DNS_DB"] = str(self.root / "unused.sqlite3")

    def run_release(self, *args, script=SCRIPT):
        return subprocess.run(
            [sys.executable, "-B", str(script), *map(str, args)],
            encoding="utf-8", capture_output=True, cwd=self.root, env=self.env, check=False,
        )

    def assert_success(self, result):
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def assert_failure(self, result, message):
        self.assertEqual(1, result.returncode, result)
        self.assertIn(message, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def args(self, command, *, revision=REVISION, version=VERSION, digest=None, python=sys.executable):
        return [
            command, "--archive", self.archive, "--version", version, "--revision", revision,
            "--sha256", digest or self.digest(), "--python", python, "--prefix", self.prefix,
        ]

    def digest(self):
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def write_archive(self, *, entry=ENTRY, extra=None):
        metadata = {"version": VERSION, "revision": REVISION}
        with tarfile.open(self.archive, "w") as archive:
            for name, mode, content in (
                ("bin/session-dns", 0o755, entry),
                ("release.json", 0o644, (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode()),
                ("src/session_dns/__init__.py", 0o644, b""),
            ):
                member = tarfile.TarInfo(name)
                member.mode = mode
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
            if extra is not None:
                archive.addfile(extra)

    def git(self, repo, *args):
        result = subprocess.run(
            ["git", "-C", str(repo), *args], cwd=self.root, check=True, text=True, capture_output=True,
        )
        return result.stdout.strip()

    def test_build_is_reproducible_and_reads_pinned_runtime_and_license(self):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.name", "Release Test")
        self.git(repo, "config", "user.email", "release-test@example.invalid")
        files = {
            "LICENSE": (REPO / "LICENSE").read_bytes(),
            "bin/session-dns": ENTRY,
            "src/session_dns/__init__.py": b"",
            "src/session_dns/data.py": b"state = 'committed'\n",
            "docs/example.md": b"exclude documentation",
            "skill/SKILL.md": b"exclude skills",
            "tests/test_fixture.py": b"exclude tests",
        }
        for name, data in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (repo / "bin/session-dns").chmod(0o755)
        self.git(repo, "add", ".")
        self.git(repo, "update-index", "--chmod=+x", "bin/session-dns")
        self.git(repo, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        pin = self.git(repo, "rev-parse", "HEAD")
        script = repo / "scripts" / "release.py"
        script.parent.mkdir()
        shutil.copyfile(SCRIPT, script)
        (repo / "src/session_dns/data.py").write_bytes(b"state = 'later commit'\n")
        self.git(repo, "add", "src/session_dns/data.py")
        self.git(repo, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-qm", "second")
        (repo / "src/session_dns/data.py").write_bytes(b"state = 'uncommitted'\n")
        other_archive = self.root / "second.tar"
        first = self.assert_success(self.run_release("build", "--revision", pin, "--output", self.archive, script=script))
        second = self.assert_success(self.run_release("build", "--revision", pin, "--output", other_archive, script=script))
        self.assertEqual({"version": VERSION, "revision": pin, "sha256": self.digest()}, first)
        self.assertEqual(first, second)
        self.assertEqual(self.archive.read_bytes(), other_archive.read_bytes())
        with tarfile.open(self.archive, "r:") as archive:
            self.assertEqual(
                ["LICENSE", "bin/session-dns", "release.json", "src/session_dns/__init__.py", "src/session_dns/data.py"],
                archive.getnames(),
            )
            self.assertEqual(files["LICENSE"], archive.extractfile("LICENSE").read())
            self.assertEqual(b"state = 'committed'\n", archive.extractfile("src/session_dns/data.py").read())
            self.assertTrue(all(member.mtime == 0 and member.uid == 0 and member.gid == 0 for member in archive))
        install = self.args("install", revision=pin)
        installed = Path(self.assert_success(self.run_release(*install))["path"])
        self.assertEqual(files["LICENSE"], (installed / "LICENSE").read_bytes())

    def test_install_verify_reinstall_and_permissions(self):
        self.write_archive()
        installed = self.assert_success(self.run_release(*self.args("install")))
        release = {"version": VERSION, "revision": REVISION, "sha256": self.digest()}
        root = self.prefix / "releases" / f"{VERSION}-{self.digest()[:12]}"
        self.assertEqual({"path": str(root), "release": release}, installed)
        self.assertEqual({"release": release}, json.loads((root / "install.json").read_text()))
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(0o755, (root / "bin/session-dns").stat().st_mode & 0o777)
        inode = root.stat().st_ino
        for command in ("verify", "install"):
            self.assertEqual(installed, self.assert_success(self.run_release(*self.args(command))))
            self.assertEqual(inode, root.stat().st_ino)
        self.assertFalse((self.root / "unused.sqlite3").exists())

    def test_concurrent_installs_publish_one_directory(self):
        self.write_archive()
        args = [sys.executable, "-B", str(SCRIPT), *map(str, self.args("install"))]
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as second:
                first_out, first_err = first.communicate(timeout=60)
                second_out, second_err = second.communicate(timeout=60)
        self.assertEqual(0, first.returncode, first_err)
        self.assertEqual(0, second.returncode, second_err)
        self.assertEqual(json.loads(first_out), json.loads(second_out))
        self.assertEqual(1, len(list((self.prefix / "releases").iterdir())))

    def test_verify_without_installation_does_not_create_directories(self):
        self.write_archive()
        # Windows words it in the user's language, with its error number.
        self.assert_failure(self.run_release(*self.args("verify")),
                            "WinError 3" if os.name == "nt" else "No such file or directory")
        self.assertFalse(self.prefix.exists())

    def test_wrong_archive_digest_or_identity_does_not_install(self):
        self.write_archive()
        for overrides, message in (
            ({"digest": "0" * 64}, "SHA-256 mismatch"),
            ({"revision": "2" * 40}, "archive metadata differs"),
            ({"version": "0.1.1"}, "archive metadata differs"),
        ):
            with self.subTest(overrides=overrides):
                self.assert_failure(self.run_release(*self.args("install", **overrides)), message)
                self.assertFalse(self.prefix.exists())

    def test_unexpected_archive_members_are_rejected_before_install(self):
        for name, kind, message in (
            ("../../escaped", tarfile.REGTYPE, "unsafe release path"),
            ("/escaped", tarfile.REGTYPE, "unsafe release path"),
            ("src/session_dns/linked.py", tarfile.SYMTYPE, "must be a regular file"),
            ("src/session_dns/linked.py", tarfile.LNKTYPE, "must be a regular file"),
            ("src/session_dns/__init__.py", tarfile.REGTYPE, "duplicate archive member"),
            ("src/session_dns/__INIT__.py", tarfile.REGTYPE, "differ only in case"),
            ("src/session_dns/__init__.py/nested.py", tarfile.REGTYPE, "also used as a directory"),
            ("install.json", tarfile.REGTYPE, "unexpected release file"),
        ):
            with self.subTest(name=name, kind=kind):
                member = tarfile.TarInfo(name)
                member.mode = 0o644
                member.type = kind
                member.linkname = "../../escaped"
                self.write_archive(extra=member)
                self.assert_failure(self.run_release(*self.args("install")), message)
                self.assertFalse(self.prefix.exists())

    def test_failed_smoke_test_leaves_destination_unpublished(self):
        self.write_archive(entry=b"raise RuntimeError('smoke failed')\n")
        result = self.run_release(*self.args("install"))
        self.assertEqual(1, result.returncode)
        self.assertIn("session-dns --help failed", result.stderr)
        self.assertIn("smoke failed", result.stderr)
        self.assertEqual([], list((self.prefix / "releases").iterdir()))

    def test_smoke_test_uses_given_python_and_requires_3_9(self):
        self.write_archive()
        fake_python = self.root / "old-python"
        fake_python.write_text("#!/bin/sh\nexit 1\n")
        fake_python.chmod(0o755)
        self.assert_failure(self.run_release(*self.args("install", python=fake_python)), "interpreter must run Python 3.9+")
        self.assertEqual([], list((self.prefix / "releases").iterdir()))

    def test_reinstall_leaves_tampered_content_untouched(self):
        self.write_archive()
        root = Path(self.assert_success(self.run_release(*self.args("install")))["path"])
        package = root / "src/session_dns"
        source = package / "__init__.py"
        receipt = root / "install.json"

        for path in (source, receipt):
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(b"modified")
                for command in ("verify", "install"):
                    self.assert_failure(self.run_release(*self.args(command)), "installed file differs")
                    self.assertEqual(b"modified", path.read_bytes())
                path.write_bytes(original)

        source.unlink()
        self.assert_failure(self.run_release(*self.args("verify")), "installed release is missing")
        target = self.root / "untrusted.py"
        target.write_bytes(b"")
        source.symlink_to(target)
        self.assert_failure(self.run_release(*self.args("install")), "unexpected entry or file type")
        source.unlink()
        source.touch()
        extra = package / "untracked.py"
        extra.touch()
        self.assert_failure(self.run_release(*self.args("verify")), "unexpected entry or file type")
        self.assertTrue(extra.is_file())

    def test_release_destination_must_not_be_a_symbolic_link(self):
        self.write_archive()
        releases = self.prefix / "releases"
        releases.mkdir(parents=True)
        destination = releases / f"{VERSION}-{self.digest()[:12]}"
        destination.symlink_to(self.root / "missing")
        self.assert_failure(self.run_release(*self.args("install")), "unexpected entry or file type")
        self.assertTrue(destination.is_symlink())


if __name__ == "__main__":
    unittest.main()
