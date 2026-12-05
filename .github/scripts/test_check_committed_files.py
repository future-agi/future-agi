"""Exercise the committed file policy against inert blobs in temporary repos."""

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).with_name("check_committed_files.py").resolve()
LIMIT = 5 * 1024 * 1024
ALLOWLIST = ".github/large-file-allowlist.txt"
CHECKER_PATH = ".github/scripts/check_committed_files.py"
ELF = b"\x7fELF inert fixture"
REVIEWED = b"# Reviewed exceptions only.\nartifact\treviewed fixture\n"
REVIEWED_SHA256 = hashlib.sha256(REVIEWED).hexdigest()


class CommittedFilesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git("init", "-q", "-b", "dev")
        self.repo.joinpath("README").write_text("test repository\n")
        self.base = self.save()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def write(self, name, data):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def save(self):
        self.git("add", "-A")
        self.git(
            "-c",
            "user.name=nik13",
            "-c",
            "user.email=8347993+nik13@users.noreply.github.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "test: stage file policy fixture",
            "-m",
            "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>",
        )
        return self.git("rev-parse", "HEAD")

    def check(self, *, base=None, head="HEAD", extra=()):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(CHECKER),
                "--base",
                base or self.base,
                "--head",
                head,
                *extra,
            ],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_binary_magic(self):
        magics = {
            "ELF": [b"\x7fELF"],
            "PE": [b"MZ"],
            "WebAssembly": [b"\0asm"],
            "Mach-O": [
                bytes.fromhex(magic)
                for magic in (
                    "feedface",
                    "cefaedfe",
                    "feedfacf",
                    "cffaedfe",
                    "cafebabe",
                    "bebafeca",
                    "cafebabf",
                    "bfbafeca",
                )
            ],
        }
        expected = []
        for kind, headers in magics.items():
            for index, header in enumerate(headers):
                path = f"fixtures/{kind} {index}"
                self.write(path, header)
                expected.append(f"{path!r}: {len(header)} bytes ({kind})")
        self.save()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), expected)

    def test_oversized_text_and_boundary(self):
        self.write("just over.txt", b"a" * (LIMIT + 1))
        self.write("within limit.txt", b"a" * LIMIT)
        self.save()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            f"'just over.txt': {LIMIT + 1} bytes (over {LIMIT} bytes)",
        )

    def test_trusted_allowlist(self):
        self.write(ALLOWLIST, b"# Reviewed entries\n#artifact\treviewed fixture\n")
        base = self.save()
        self.write("#artifact", ELF)
        self.save()
        result = self.check(base=base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("succeeded", result.stdout)

    def test_candidate_cannot_allowlist_itself(self):
        self.write(ALLOWLIST, b"retained artifact\tcandidate claim\n")
        self.write("retained artifact", ELF)
        self.save()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'retained artifact'", result.stdout)

    def test_rejects_invalid_candidate_allowlist(self):
        self.write(ALLOWLIST, b"artifact with no reason\n")
        self.save()
        result = self.check()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("tab-separated reason", result.stderr)

    def test_deleted_binary_is_ignored(self):
        self.write("old binary", ELF)
        base = self.save()
        self.repo.joinpath("old binary").unlink()
        self.save()
        result = self.check(base=base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 added or changed files", result.stdout)

    def test_renamed_small_file_is_allowed(self):
        self.git("mv", "README", "small renamed file")
        self.save()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 added or changed files", result.stdout)

    def test_exemption_does_not_follow_renamed_blob(self):
        self.write(ALLOWLIST, b"old binary\treviewed fixture\n")
        self.write("old binary", ELF)
        base = self.save()
        self.git("mv", "old binary", "new binary")
        self.save()
        result = self.check(base=base)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'new binary'", result.stdout)

    def test_modified_blob_uses_committed_bytes_and_escapes_filename(self):
        name = "file\nwith newline"
        self.write(name, b"text")
        base = self.save()
        self.write(name, ELF)
        head = self.save()
        self.write(name, b"uncommitted text")
        result = self.check(base=base, head=head)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(), [f"{name!r}: {len(ELF)} bytes (ELF)"]
        )

    def test_type_changed_path_is_inspected(self):
        source = self.repo / "link"
        source.symlink_to("README")
        base = self.save()
        source.unlink()
        self.write("link", ELF)
        self.save()
        result = self.check(base=base)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'link'", result.stdout)

    def test_uses_target_allowlist_and_merge_base_diff(self):
        self.git("switch", "-q", "-c", "candidate")
        self.write("approved", ELF)
        candidate = self.save()
        self.git("switch", "-q", "dev")
        self.write(ALLOWLIST, b"approved\treviewed fixture\n")
        self.write("target-only", ELF)
        target = self.save()
        result = self.check(base=target, head=candidate)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 added or changed files", result.stdout)

    # A target that predates the policy (no checker, no allowlist), as main
    # does before its first promotion that carries both.
    def bootstrap(self, *, allowlist=REVIEWED, sha256=REVIEWED_SHA256):
        self.write(ALLOWLIST, allowlist)
        self.write("artifact", ELF)
        self.save()
        return self.check(extra=("--bootstrap-allowlist-sha256", sha256))

    def test_bootstrap_takes_the_reviewed_candidate_allowlist(self):
        result = self.bootstrap()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("succeeded", result.stdout)

    def test_bootstrap_fails_on_any_other_allowlist_bytes(self):
        result = self.bootstrap(allowlist=REVIEWED + b"other\tunreviewed\n")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("not the reviewed bootstrap allowlist", result.stderr)

    def test_bootstrap_without_a_candidate_allowlist_exempts_nothing(self):
        self.write("artifact", ELF)
        self.save()
        result = self.check(extra=("--bootstrap-allowlist-sha256", REVIEWED_SHA256))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'artifact'", result.stdout)

    def test_without_the_bootstrap_option_the_candidate_cannot_allowlist(self):
        self.write(ALLOWLIST, REVIEWED)
        self.write("artifact", ELF)
        self.save()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'artifact'", result.stdout)

    def test_target_allowlist_wins_once_present(self):
        self.write(ALLOWLIST, b"something else\treviewed fixture\n")
        self.base = self.save()
        result = self.bootstrap()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'artifact'", result.stdout)

    def test_target_with_the_checker_uses_its_own_allowlist(self):
        self.write(CHECKER_PATH, b"# the target's copy of the checker\n")
        self.base = self.save()
        result = self.bootstrap()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'artifact'", result.stdout)

    def test_rejects_a_malformed_bootstrap_digest(self):
        result = self.bootstrap(sha256=REVIEWED_SHA256.upper())
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("lowercase hex SHA-256", result.stderr)


if __name__ == "__main__":
    unittest.main()
