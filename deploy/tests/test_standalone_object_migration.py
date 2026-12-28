"""The Standalone object store migration: the copier
(deploy/standalone/bin/migrate_objects.py) against in-memory stores and temp
directories, and how deploy/standalone/migrate-object-store and
scripts/install-smoke.sh call it. Nothing here starts a store or a container.
Standard library only, except the one test that reads a listing with the minio
client of the image."""

from __future__ import annotations

import ast
import contextlib
import errno
import fnmatch
import hashlib
import http.server
import importlib.util
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
STANDALONE = ROOT / "deploy" / "standalone"
COPIER = STANDALONE / "bin" / "migrate_objects.py"
SCRIPT = STANDALONE / "migrate-object-store"
SMOKE = ROOT / "scripts" / "install-smoke.sh"
REHEARSAL = ROOT / "deploy" / "tests" / "standalone_object_migration_rehearsal.sh"

_spec = importlib.util.spec_from_file_location("migrate_objects", COPIER)
mo = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mo  # dataclasses resolve annotations through it
_spec.loader.exec_module(mo)


def etag(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class FakeStore:
    """An S3 store in memory: bucket -> key -> (bytes, lower-case headers)."""

    def __init__(self):
        self.objects: dict[str, dict[str, tuple[bytes, dict[str, str]]]] = {}
        self.policies: dict[str, str] = {}
        self.versioning_status: dict[str, str] = {}
        self.version_histories: dict[str, tuple[int, int, list[str]]] = {}
        self.encrypted_buckets: set[str] = set()
        self.uploads: dict[str, int] = {}
        self.refuse_policies = False
        self.refuse_minio_condition_policies = False
        self.unsigned_overrides: dict[tuple[str, str], int] = {}
        self.corrupt_reads: set[tuple[str, str]] = set()
        self.fail_puts_after: int | None = None
        self.puts = 0

    def add(self, bucket, key, data, content_type="application/octet-stream", **more):
        headers = {"content-type": content_type}
        headers.update((name.lower(), value) for name, value in more.items())
        self.objects.setdefault(bucket, {})[key] = (data, headers)

    def buckets(self):
        return sorted(self.objects)

    def bucket_exists(self, bucket):
        return bucket in self.objects

    def make_bucket(self, bucket):
        self.objects.setdefault(bucket, {})

    def remove(self, bucket, key):
        self.objects.get(bucket, {}).pop(key, None)

    def remove_bucket(self, bucket):
        assert not self.objects.get(bucket), "the bucket still has objects"
        self.objects.pop(bucket, None)

    def versioning(self, bucket):
        return self.versioning_status.get(bucket, "Off")

    def version_history(self, bucket):
        return self.version_histories.get(bucket, (0, 0, []))

    def default_encryption(self, bucket):
        return bucket in self.encrypted_buckets

    def policy(self, bucket):
        return self.policies.get(bucket)

    def set_policy(self, bucket, policy):
        if self.refuse_policies:
            raise mo.StoreError("MalformedPolicy", "policy has invalid condition")
        if (
            self.refuse_minio_condition_policies
            and "aws:principaltype" in policy.lower()
        ):
            raise mo.StoreError("MalformedPolicy", "policy has invalid condition")
        self.policies[bucket] = policy

    def unsigned_status(self, bucket, key):
        if (bucket, key) in self.unsigned_overrides:
            return self.unsigned_overrides[(bucket, key)]
        if key not in self.objects.get(bucket, {}):
            return 404
        allows_whole, denied = mo._policy_anonymous_access_rules(
            bucket, self.policies.get(bucket)
        )
        if not allows_whole:
            return 403
        if any(fnmatch.fnmatchcase(key, pat) for pat in denied):
            return 403
        return 200

    def list_objects(self, bucket):
        for key in sorted(self.objects.get(bucket, {})):
            data = self.objects[bucket][key][0]
            yield mo.Listed(key, len(data), etag(data))

    def head(self, bucket, key):
        try:
            data, headers = self.objects[bucket][key]
        except KeyError:
            raise mo.StoreError("NoSuchKey") from None
        extra = {"content-length": str(len(data)), "etag": etag(data)}
        return mo.Head(len(data), etag(data), {**headers, **extra})

    def size_of(self, bucket, key):
        try:
            return self.head(bucket, key).size
        except mo.StoreError:
            return None

    def open(self, bucket, key):
        data = self.objects[bucket][key][0]
        if (bucket, key) in self.corrupt_reads:
            data = b"X" + data[1:]
        return io.BytesIO(data)

    def put(self, bucket, key, reader, size, content_type, metadata):
        if self.fail_puts_after is not None and self.puts >= self.fail_puts_after:
            raise mo.StoreError("InternalError", "the store stopped")
        chunks = []
        while chunk := reader.read(4096):
            chunks.append(chunk)
        data = b"".join(chunks)
        assert len(data) == size
        self.puts += 1
        self.add(bucket, key, data, content_type, **metadata)

    def incomplete_uploads(self, bucket):
        return self.uploads.get(bucket, 0)


POLICY = json.dumps(
    {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": ["*"]},
                "Action": ["s3:GetObject"],
                "Resource": ["arn:aws:s3:::futureagi/*"],
            }
        ],
    }
)


# bucket -> (key, kind, latest), as MinIO lists a bucket with versioning.
VERSIONS = {
    "omega-hub": (
        ("bundles/gone.txt", "DeleteMarker", "true"),
        ("bundles/gone.txt", "Version", "false"),
        ("bundles/notes.txt", "Version", "true"),
        ("bundles/notes.txt", "Version", "false"),
        ("bundles/notes.txt", "Version", "false"),
        ("bundles/once.txt", "Version", "true"),
    ),
    "rewritten": (
        ("bundles/notes.txt", "Version", "true"),
        ("bundles/notes.txt", "Version", "false"),
    ),
    "no-history": (("bundles/once.txt", "Version", "true"),),
}


@contextlib.contextmanager
def versions_store():
    """host:port of a stand-in that answers the version listings in VERSIONS."""

    class Answers(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            assert "versions" in urllib.parse.parse_qs(url.query, True), self.path
            bucket = url.path.strip("/")
            rows = "".join(
                f"<{kind}><Key>{key}</Key><VersionId>v{number}</VersionId>"
                f"<IsLatest>{latest}</IsLatest>"
                "<LastModified>2026-12-01T09:00:00.000Z</LastModified>"
                + ("<ETag>&quot;e&quot;</ETag><Size>5</Size>" if kind == "Version" else "")
                + f"</{kind}>"
                for number, (key, kind, latest) in enumerate(VERSIONS[bucket])
            )
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f"<Name>{bucket}</Name><Prefix></Prefix><MaxKeys>1000</MaxKeys>"
                f"<IsTruncated>false</IsTruncated>{rows}</ListVersionsResult>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answers)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def source_store() -> FakeStore:
    src = FakeStore()
    src.add("futureagi", "small.txt", b"hello", "text/plain")
    src.add("futureagi", "a/b/c.bin", bytes(range(256)) * 40)
    src.add("futureagi", "spaces and ünïcödé/文件 1.txt", "é".encode(), "text/plain")
    src.add(
        "futureagi",
        "report.json",
        b"{}",
        "application/json",
        **{
            "Content-Disposition": 'attachment; filename="report.json"',
            "Cache-Control": "max-age=60",
            "x-amz-meta-origin": "seed",
        },
    )
    src.add("futureagi", "empty.bin", b"")
    src.add("futureagi", "folder/", b"")
    src.add("other", "x.txt", b"x")
    src.policies["futureagi"] = POLICY
    src.uploads["futureagi"] = 1
    return src


class QuietTestCase(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stderr = io.StringIO()
        self.enterContext(contextlib.redirect_stderr(self.stderr))
        # The copy and the swap check the free space; a test that needs a
        # full volume patches it again.
        self.free = self.enterContext(
            mock.patch.object(mo, "disk_free", return_value=1 << 50)
        )

    def manifest_rows(self) -> list[dict]:
        path = self.data / mo.WORKDIR / mo.MANIFEST
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]


class CopyTests(QuietTestCase):
    def test_every_object_is_copied_with_its_metadata_and_recorded(self):
        src, dst = source_store(), FakeStore()

        counts = mo.run_copy(src, dst, self.data)

        self.assertEqual(counts, {"futureagi": 6, "other": 1})
        for bucket, objects in src.objects.items():
            for key, (data, headers) in objects.items():
                with self.subTest(bucket=bucket, key=key):
                    copied, copied_headers = dst.objects[bucket][key]
                    self.assertEqual(copied, data)
                    self.assertEqual(
                        mo.transfer_headers(copied_headers),
                        mo.transfer_headers(headers),
                    )
        self.assertEqual(
            dst.objects["futureagi"]["report.json"][1]["content-disposition"],
            'attachment; filename="report.json"',
        )
        rows = {(row["bucket"], row["key"]): row for row in self.manifest_rows()}
        self.assertEqual(len(rows), len(self.manifest_rows()))
        self.assertEqual(
            set(rows), {(b, k) for b, objects in src.objects.items() for k in objects}
        )
        self.assertEqual(
            rows[("futureagi", "small.txt")],
            {
                "bucket": "futureagi",
                "key": "small.txt",
                "sha256": hashlib.sha256(b"hello").hexdigest(),
                "size": 5,
                "src_etag": etag(b"hello"),
                "src_modified": "",
            },
        )
        state = mo.read_state(self.data)
        self.assertEqual(state["phase"], "copied")
        self.assertEqual(state["buckets"], {"futureagi": 6, "other": 1})
        self.assertEqual(state["incomplete_uploads"], {"futureagi": 1, "other": 0})

    def test_the_bucket_policy_is_copied_when_the_new_store_accepts_it(self):
        src, dst = source_store(), FakeStore()

        mo.run_copy(src, dst, self.data)

        self.assertEqual(dst.policies, {"futureagi": POLICY})
        self.assertEqual(
            mo.read_state(self.data)["policies"],
            {"futureagi": "copied", "other": "none"},
        )

    def test_a_refused_minio_policy_is_translated_to_equivalent_versity_policy(self):
        minio_policy = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi/*"],
                    },
                    {
                        "Sid": mo.PRIVATE_OBJECTS_SID,
                        "Effect": "Deny",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": [
                            "arn:aws:s3:::futureagi/agent-fix/*",
                            "arn:aws:s3:::futureagi/custom-secret/*",
                        ],
                        "Condition": {
                            "StringEquals": {"aws:principaltype": ["Anonymous"]}
                        },
                    },
                ],
            }
        )
        src, dst = source_store(), FakeStore()
        src.add("futureagi", "agent-fix/source.py", b"secret", "text/plain")
        src.add("futureagi", "custom-secret/token.txt", b"secret", "text/plain")
        src.policies["futureagi"] = minio_policy
        dst.refuse_minio_condition_policies = True

        mo.run_copy(src, dst, self.data)

        self.assertEqual(
            mo.read_state(self.data)["policies"],
            {"futureagi": "translated", "other": "none"},
        )
        written = json.loads(dst.policies["futureagi"])
        self.assertNotIn("aws:principaltype", dst.policies["futureagi"].lower())
        deny_stmt = next(s for s in written["Statement"] if s["Effect"] == "Deny")
        self.assertNotIn("Condition", deny_stmt)
        self.assertIn("arn:aws:s3:::futureagi/custom-secret/*", deny_stmt["Resource"])
        for prefix in mo.PRIVATE_PREFIXES:
            self.assertIn(f"arn:aws:s3:::futureagi/{prefix}*", deny_stmt["Resource"])
        self.assertEqual(dst.unsigned_status("futureagi", "small.txt"), 200)
        self.assertEqual(dst.unsigned_status("futureagi", "agent-fix/source.py"), 403)
        self.assertEqual(
            dst.unsigned_status("futureagi", "custom-secret/token.txt"), 403
        )
        self.assertEqual(dst.unsigned_status("other", "x.txt"), 403)

    def test_a_refused_policy_that_cannot_be_expressed_safely_is_refused(self):
        cases = {
            "narrow prefix allow": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi/public/*"],
                    }
                ],
            },
            "allow with condition": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi/*"],
                        "Condition": {"IpAddress": {"aws:SourceIp": "10.0.0.0/8"}},
                    }
                ],
            },
            "named principal": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["arn:aws:iam::123:user/reader"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi/*"],
                    }
                ],
            },
            "whole bucket denied": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi/*"],
                    },
                    {
                        "Effect": "Deny",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi/*"],
                    },
                ],
            },
            "NotResource": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "NotResource": ["arn:aws:s3:::futureagi/private/*"],
                    }
                ],
            },
            "both original and equivalent refused": json.loads(POLICY),
        }
        for name, policy_doc in cases.items():
            with self.subTest(name):
                src, dst = source_store(), FakeStore()
                src.policies["futureagi"] = json.dumps(policy_doc)
                dst.refuse_policies = True
                with self.assertRaises(mo.Refusal):
                    mo.copy_policy(src, dst, "futureagi")
                self.assertNotIn("futureagi", dst.policies)

    def test_post_copy_unsigned_access_verification(self):
        cases = (
            ("public 403", ("futureagi", "a/b/c.bin"), 403, "expected 200"),
            (
                "private 200",
                ("futureagi", "agent-fix/source.py"),
                200,
                "expected 403",
            ),
            ("private bucket 200", ("other", "x.txt"), 200, "expected 403"),
        )
        for label, target_key, status_code, expected_msg in cases:
            with self.subTest(label):
                data = Path(self.enterContext(tempfile.TemporaryDirectory()))
                src, dst = source_store(), FakeStore()
                src.add("futureagi", "agent-fix/source.py", b"secret", "text/plain")
                src.policies["futureagi"] = json.dumps(
                    mo.versity_bucket_policy("futureagi")
                )
                dst.unsigned_overrides[target_key] = status_code
                with self.assertRaises(mo.MigrationError) as failed:
                    mo.run_copy(src, dst, data)
                self.assertIn(expected_msg, str(failed.exception))

    def test_a_rerun_copies_nothing_again(self):
        src, dst = source_store(), FakeStore()
        mo.run_copy(src, dst, self.data)
        puts = dst.puts
        manifest = (self.data / mo.WORKDIR / mo.MANIFEST).read_bytes()

        mo.run_copy(src, dst, self.data)

        self.assertEqual(dst.puts, puts)
        self.assertEqual((self.data / mo.WORKDIR / mo.MANIFEST).read_bytes(), manifest)

    def test_a_stopped_copy_continues_and_records_each_object_once(self):
        reference = Path(self.enterContext(tempfile.TemporaryDirectory()))
        mo.run_copy(source_store(), FakeStore(), reference)
        expected = sorted(
            (reference / mo.WORKDIR / mo.MANIFEST).read_text().splitlines()
        )
        src, dst = source_store(), FakeStore()
        dst.fail_puts_after = 3

        with self.assertRaises(mo.MigrationError) as stopped:
            mo.run_copy(src, dst, self.data)

        self.assertIn("InternalError", str(stopped.exception))
        self.assertEqual(mo.read_state(self.data)["phase"], "copy-failed")
        self.assertEqual(len(self.manifest_rows()), 3)
        # A stop in the middle of a line leaves it unfinished.
        with open(self.data / mo.WORKDIR / mo.MANIFEST, "a", encoding="utf-8") as f:
            f.write('{"bucket": "futureagi", "ke')
        dst.fail_puts_after = None

        mo.run_copy(src, dst, self.data)

        manifest = (self.data / mo.WORKDIR / mo.MANIFEST).read_text()
        self.assertEqual(sorted(manifest.splitlines()), expected)
        self.assertEqual(dst.puts, 7)
        self.assertIn("dropped the unfinished last line", self.stderr.getvalue())
        self.assertEqual(mo.read_state(self.data)["phase"], "copied")
        self.assertNotIn("errors", mo.read_state(self.data))

    def test_a_rerun_drops_what_the_old_store_deleted_since(self):
        src, dst = source_store(), FakeStore()
        dst.fail_puts_after = 6
        with self.assertRaises(mo.MigrationError):
            mo.run_copy(src, dst, self.data)
        copied = {(row["bucket"], row["key"]) for row in self.manifest_rows()}
        self.assertIn(("futureagi", "small.txt"), copied)
        # The old release runs in between and deletes an object and a bucket.
        del src.objects["futureagi"]["small.txt"]
        del src.objects["other"]
        dst.add("other", "x.txt", b"x")
        dst.fail_puts_after = None

        counts = mo.run_copy(src, dst, self.data)

        self.assertEqual(counts, {"futureagi": 5})
        self.assertNotIn("small.txt", dst.objects["futureagi"])
        self.assertNotIn("other", dst.objects)
        keys = {(row["bucket"], row["key"]) for row in self.manifest_rows()}
        self.assertNotIn(("futureagi", "small.txt"), keys)
        self.assertFalse(any(bucket == "other" for bucket, _ in keys))
        self.assertEqual(mo.read_state(self.data)["phase"], "copied")
        self.assertIn(
            "copy records of objects the old store does not hold now were removed",
            self.stderr.getvalue(),
        )

    def test_a_copy_that_reads_back_differently_fails_and_is_not_recorded(self):
        src, dst = source_store(), FakeStore()
        dst.corrupt_reads.add(("futureagi", "small.txt"))

        with self.assertRaises(mo.MigrationError) as failed:
            mo.run_copy(src, dst, self.data)

        message = str(failed.exception)
        self.assertIn("futureagi/small.txt: its sha256 read back", message)
        self.assertIn("/data/objects is unchanged", message)
        keys = {row["key"] for row in self.manifest_rows()}
        self.assertNotIn("small.txt", keys)
        self.assertIn("report.json", keys)
        state = mo.read_state(self.data)
        self.assertEqual(state["phase"], "copy-failed")
        self.assertEqual(len(state["errors"]), 1)

    def test_metadata_the_new_store_drops_fails_the_copy(self):
        src, dst = source_store(), FakeStore()
        original_put = dst.put

        def put_without_metadata(bucket, key, reader, size, content_type, metadata):
            original_put(bucket, key, reader, size, content_type, {})

        dst.put = put_without_metadata

        with self.assertRaises(mo.MigrationError) as failed:
            mo.run_copy(src, dst, self.data)

        message = str(failed.exception)
        self.assertIn("futureagi/report.json: the new store does not return", message)
        self.assertNotIn("small.txt:", message)

    def test_keys_a_directory_tree_cannot_hold_are_refused_before_any_copy(self):
        src, dst = FakeStore(), FakeStore()
        src.add("futureagi", "a", b"1")
        src.add("futureagi", "a/b", b"2")
        src.add("futureagi", "dir/", b"data")
        src.add("futureagi", "ok.txt", b"ok")

        with self.assertRaises(mo.Refusal) as refused:
            mo.run_copy(src, dst, self.data)

        message = str(refused.exception)
        self.assertIn("nothing was copied", message)
        self.assertIn(
            "bucket futureagi: 1 keys that are an object and the folder of others"
            " too: 'a and a/b'",
            message,
        )
        self.assertIn("folder markers (keys ending in '/') with data: 'dir/'", message)
        self.assertEqual(dst.objects, {})
        self.assertFalse((self.data / mo.WORKDIR).exists())

    def test_versioned_bucket_without_older_versions_proceeds_without_latest_only(self):
        src, dst = source_store(), FakeStore()
        src.add("omega-hub", "bundle.tar.gz", b"v1")
        src.versioning_status["omega-hub"] = "Enabled"
        src.version_histories["omega-hub"] = (0, 0, [])

        counts = mo.run_copy(src, dst, self.data, latest_only=False)

        self.assertEqual(counts["omega-hub"], 1)
        self.assertIn(
            "bucket omega-hub: versioning is Enabled, but it holds no older"
            " versions or delete markers; proceeding.",
            self.stderr.getvalue(),
        )

    def test_versioned_buckets_with_older_versions_are_refused_with_exact_command(self):
        src, dst = source_store(), FakeStore()
        src.versioning_status["futureagi"] = "Enabled"
        src.version_histories["futureagi"] = (2, 1, ["old.txt", "deleted.txt"])
        cmd = "deploy/standalone/migrate-object-store --to-image futureagi/standalone:v1.69.0 --latest-only"

        with self.assertRaises(mo.Refusal) as refused:
            mo.scan(src, latest_only=False, retry_command=cmd)

        msg = str(refused.exception)
        self.assertIn("bucket futureagi: versioning is Enabled", msg)
        self.assertIn(
            "2 older versions and 1 delete marker that --latest-only would drop", msg
        )
        self.assertIn("'old.txt', 'deleted.txt'", msg)
        self.assertIn(cmd, msg)
        self.assertEqual(dst.objects, {})
        counts = mo.run_copy(src, dst, self.data, latest_only=True)
        self.assertEqual(counts["futureagi"], 6)

    def test_the_copier_counts_versions_as_the_real_client_lists_them(self):
        """Its is_latest is the listing's text, never True or False."""
        if importlib.util.find_spec("minio") is None and not os.environ.get("CI"):
            self.skipTest("needs the minio client (pip install minio)")
        with versions_store() as endpoint:
            store = mo.MinioStore(endpoint, "user", "password")
            self.assertEqual(
                store.version_history("omega-hub"),
                (3, 1, ["bundles/gone.txt", "bundles/notes.txt"]),
            )
            self.assertEqual(store.version_history("no-history"), (0, 0, []))
            # Without a delete marker, older versions alone refuse the move.
            self.assertEqual(
                store.version_history("rewritten"), (1, 0, ["bundles/notes.txt"])
            )

    def test_encrypted_objects_and_buckets_are_refused(self):
        src = source_store()
        sse = {"x-amz-server-side-encryption": "AES256"}
        src.add("futureagi", "sealed.bin", b"s", **sse)
        src.encrypted_buckets.add("other")

        with self.assertRaises(mo.Refusal) as refused:
            mo.run_copy(src, FakeStore(), self.data)

        message = str(refused.exception)
        self.assertIn("bucket futureagi: 1 objects stored encrypted:", message)
        self.assertIn("encrypted: 'sealed.bin'", message)
        self.assertIn("bucket other: default encryption is set", message)

    def test_more_than_the_sample_of_keys_is_counted_not_listed(self):
        src = FakeStore()
        for number in range(mo.SAMPLE + 5):
            src.add("futureagi", f"k{number:03}", b"1")
            src.add("futureagi", f"k{number:03}/child", b"2")

        with self.assertRaises(mo.Refusal) as refused:
            mo.run_copy(src, FakeStore(), self.data)

        self.assertIn(f"{mo.SAMPLE + 5} keys that are", str(refused.exception))
        self.assertIn("and 5 more", str(refused.exception))


class PureLogicTests(unittest.TestCase):
    def test_posix_problems(self):
        cases = [
            ([("a", 1), ("a/b", 1)], {"file_and_directory": ["a and a/b"]}),
            ([("x", 1), ("x/", 0)], {"file_and_directory": ["x and x/"]}),
            ([("x", 1), ("x/y/z", 1)], {"file_and_directory": ["x and x/y/z"]}),
            ([("d/", 3)], {"directory_marker_with_data": ["d/"]}),
            (
                [(key, 1) for key in ("a//b", "/lead", "a/./b", "a/../b", "n" * 256)],
                {"invalid_path": ["a//b", "/lead", "a/./b", "a/../b", "n" * 256]},
            ),
            ([("a/b", 1), ("a/c", 1), ("a/", 0), ("ünï/文件", 1), ("n" * 255, 1)], {}),
        ]
        for keys, expected in cases:
            with self.subTest(keys=keys):
                self.assertEqual(mo.posix_problems(keys), expected)

    def test_transfer_headers(self):
        self.assertEqual(
            mo.transfer_headers(
                {
                    "Content-Type": "text/plain",
                    "Cache-Control": "no-cache",
                    "Content-Disposition": "inline",
                    "X-Amz-Meta-Origin": "seed",
                    "ETag": "abc",
                    "Content-Length": "3",
                    "Last-Modified": "Sat, 12 Dec 2026 10:00:00 GMT",
                    "x-amz-request-id": "1",
                }
            ),
            (
                "text/plain",
                {
                    "Cache-Control": "no-cache",
                    "Content-Disposition": "inline",
                    "x-amz-meta-origin": "seed",
                },
            ),
        )
        self.assertEqual(mo.transfer_headers({}), ("application/octet-stream", {}))

    def test_part_sizes(self):
        self.assertEqual(mo.part_size_for(0), 64 * mo.MIB)
        self.assertEqual(mo.part_size_for(10), 64 * mo.MIB)
        self.assertEqual(mo.part_size_for(500 * mo.GIB), 64 * mo.MIB)
        for size in (600 * mo.GIB, 5 * 1024 * mo.GIB):
            with self.subTest(size=size):
                part = mo.part_size_for(size)
                self.assertEqual(part % mo.MIB, 0)
                self.assertLessEqual(math.ceil(size / part), mo.MAX_PARTS)
                self.assertLessEqual(part, 5 * mo.GIB)

    def test_required_free_bytes(self):
        self.assertEqual(mo.required_free_bytes(0), mo.GIB)
        self.assertEqual(mo.required_free_bytes(100 * mo.GIB), 106 * mo.GIB)
        self.assertEqual(mo.required_free_bytes(100), 105 + mo.GIB)
        self.assertEqual(mo.required_free_bytes(100 * mo.GIB, 50 * mo.GIB), 56 * mo.GIB)
        self.assertEqual(mo.required_free_bytes(10, 2 * mo.GIB), 0)
        self.assertEqual(
            mo.required_free_bytes(0, files=3), 3 * mo.SIDECAR_ALLOWANCE + mo.GIB
        )

    def test_disk_usage_counts_blocks_and_at_least_the_size(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "a").write_bytes(b"x")
        (root / "d").mkdir()
        (root / "d" / "b").write_bytes(b"y" * 10000)

        used, files = mo.disk_usage(root)

        self.assertEqual(files, 2)
        expected = sum(
            max(path.lstat().st_blocks * 512, path.lstat().st_size)
            for path in (root / "a", root / "d" / "b")
        )
        self.assertEqual(used, expected)
        self.assertGreaterEqual(used, 10001)


def make_minio_tree(data: Path) -> None:
    objects = data / mo.OBJECTS
    (objects / ".minio.sys").mkdir(parents=True)
    (objects / ".minio.sys" / "format.json").write_text('{"version":"1"}')
    (objects / "futureagi" / "small.txt").mkdir(parents=True)
    (objects / "futureagi" / "small.txt" / "xl.meta").write_bytes(b"x" * 1000)


def make_copy(data: Path, run: str = "") -> None:
    """A verified copy, as the copy step of run leaves it: phase copied, with
    the fingerprint of MinIO's files it checked."""
    (data / mo.NEW / "futureagi").mkdir(parents=True)
    (data / mo.NEW / "futureagi" / "small.txt").write_bytes(b"hello")
    (data / mo.NEW_META / "futureagi").mkdir(parents=True)
    state = {
        "phase": "copied",
        "buckets": {"futureagi": 1},
        "source_tree": mo.source_fingerprint(data),
    }
    if run:
        state["copied_run"] = run
    mo.write_state(data, state)


class DataTreeTests(QuietTestCase):
    def setUp(self):
        super().setUp()
        stub = Path(self.enterContext(tempfile.TemporaryDirectory())) / "versitygw"
        stub.write_text("#!/bin/sh\n")
        stub.chmod(0o755)
        self.versitygw = str(stub)

    def preflight(self, free: int = 1 << 50) -> dict[str, str]:
        with mock.patch.object(mo, "disk_free", return_value=free):
            return mo.preflight(self.data, versitygw=self.versitygw)

    def test_nothing_to_migrate_without_minio_data(self):
        self.assertEqual(self.preflight(), {"status": "nothing"})
        (self.data / mo.OBJECTS / "futureagi").mkdir(parents=True)
        self.assertEqual(self.preflight(), {"status": "nothing"})

    def test_a_tree_with_minio_data_needs_a_copy_and_the_space_for_it(self):
        make_minio_tree(self.data)
        # What the files take on disk: their blocks, at least their size.
        used, files = mo.disk_usage(self.data / mo.OBJECTS)
        self.assertEqual(files, 2)
        self.assertGreaterEqual(used, 1000 + len('{"version":"1"}'))
        needed = mo.required_free_bytes(used, files=files)
        self.assertEqual(
            needed,
            -(-used * 105 // 100) + 2 * mo.SIDECAR_ALLOWANCE + mo.GIB,
        )

        found = self.preflight(free=needed)

        info = (self.data / mo.OBJECTS).stat()
        self.assertEqual(
            found,
            {
                "status": "copy",
                "owner": f"{info.st_uid}:{info.st_gid}",
                "used": str(used),
                "free": str(needed),
                "needed": str(needed),
            },
        )

    def test_too_little_free_space_is_refused_with_both_numbers(self):
        make_minio_tree(self.data)
        used, files = mo.disk_usage(self.data / mo.OBJECTS)
        needed = mo.required_free_bytes(used, files=files)

        with self.assertRaises(mo.Refusal) as refused:
            self.preflight(free=needed - 1)

        message = str(refused.exception)
        self.assertIn("not enough free space on the volume", message)
        self.assertIn(f"({needed - 1} bytes) free", message)
        self.assertIn(f"({needed} bytes) needed", message)
        self.assertIn("Nothing was changed", message)

    def test_a_restore_that_stopped_is_refused_before_the_done_marker(self):
        make_minio_tree(self.data)
        make_copy(self.data)
        mo.swap(self.data)
        state = mo.read_state(self.data)
        state["phase"] = "restoring"
        mo.write_state(self.data, state)
        self.assertTrue((self.data / mo.WORKDIR / mo.DONE).exists())

        with self.assertRaises(mo.Refusal) as refused:
            self.preflight()

        self.assertIn("--restore-legacy again", str(refused.exception))

    def test_a_minio_marker_without_its_format_file_is_refused(self):
        (self.data / mo.OBJECTS / ".minio.sys").mkdir(parents=True)

        with self.assertRaises(mo.Refusal) as refused:
            self.preflight()

        message = str(refused.exception)
        self.assertIn("/data/objects/.minio.sys is there without format.json", message)
        self.assertIn("Nothing was changed", message)

    def test_an_image_without_versitygw_is_refused(self):
        make_minio_tree(self.data)
        with self.assertRaises(mo.Refusal) as refused:
            mo.preflight(self.data, versitygw=str(self.data / "missing"))
        self.assertIn("--to-image", str(refused.exception))

    def test_prepare_target_makes_the_new_tree_for_the_objects_user(self):
        make_minio_tree(self.data)
        self.data.chmod(0o700)

        mo.prepare_target(self.data, "old", "new", uid=os.getuid(), gid=os.getgid())

        for name in (mo.NEW, mo.NEW_META):
            self.assertEqual((self.data / name).stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o710)
        state = mo.read_state(self.data)
        self.assertEqual(
            (state["phase"], state["source"], state["target"]),
            ("stopped", "old", "new"),
        )

    def test_swap_puts_the_copy_in_place_and_keeps_the_minio_tree(self):
        make_minio_tree(self.data)
        make_copy(self.data)

        mo.swap(self.data)

        copied = self.data / "objects/futureagi/small.txt"
        self.assertEqual(copied.read_bytes(), b"hello")
        legacy = self.data / "objects.minio-legacy"
        self.assertTrue((legacy / ".minio.sys/format.json").is_file())
        self.assertTrue((self.data / "objects-meta/futureagi").is_dir())
        self.assertFalse((self.data / mo.NEW).exists())
        self.assertFalse((self.data / mo.NEW_META).exists())
        self.assertFalse((self.data / mo.META_PRE).exists())
        done = json.loads((self.data / mo.WORKDIR / mo.DONE).read_text())
        self.assertEqual(done["buckets"], {"futureagi": 1})
        self.assertEqual(self.preflight(), {"status": "done"})
        self.assertIn("/data/objects.minio-legacy (1015 bytes)", self.stderr.getvalue())

    def test_swap_keeps_an_existing_metadata_directory_aside(self):
        make_minio_tree(self.data)
        make_copy(self.data)
        (self.data / mo.META).mkdir()

        mo.swap(self.data)

        self.assertTrue((self.data / mo.META_PRE).is_dir())
        self.assertTrue((self.data / "objects-meta/futureagi").is_dir())

    def test_swap_continues_after_a_stop_between_renames(self):
        for recorded in (0, 1):
            with self.subTest(recorded=recorded):
                data = Path(self.enterContext(tempfile.TemporaryDirectory()))
                make_minio_tree(data)
                make_copy(data)
                os.rename(data / mo.OBJECTS, data / mo.LEGACY)
                # recorded=0: the stop came before the state file had the step.
                mo.write_state(
                    data,
                    {"phase": "swapping", "swap_steps": recorded, "buckets": {}},
                )

                mo.swap(data)

                copied = data / "objects/futureagi/small.txt"
                self.assertEqual(copied.read_bytes(), b"hello")
                self.assertTrue((data / mo.LEGACY / ".minio.sys").is_dir())
                self.assertTrue((data / mo.WORKDIR / mo.DONE).is_file())

    def test_swap_refuses_without_a_verified_copy(self):
        make_minio_tree(self.data)
        make_copy(self.data)
        mo.write_state(self.data, {"phase": "copy-failed"})

        with self.assertRaises(mo.Refusal):
            mo.swap(self.data)

        self.assertTrue((self.data / mo.OBJECTS / ".minio.sys").is_dir())
        self.assertTrue((self.data / mo.NEW).is_dir())

    def test_swap_stops_when_both_names_exist(self):
        make_minio_tree(self.data)
        make_copy(self.data)
        (self.data / mo.LEGACY).mkdir()

        with self.assertRaises(mo.MigrationError) as stopped:
            mo.swap(self.data)

        self.assertIn("both exist", str(stopped.exception))
        self.assertTrue((self.data / mo.OBJECTS / ".minio.sys").is_dir())

    def test_restore_puts_the_minio_tree_back_and_keeps_the_copy(self):
        make_minio_tree(self.data)
        make_copy(self.data)
        mo.swap(self.data)
        # Uploaded after the migration: kept aside, never deleted.
        (self.data / "objects/futureagi/later.txt").write_bytes(b"later")
        # The migrated store's older versions go aside with its tree.
        (self.data / mo.VERSIONS / "futureagi").mkdir(parents=True)

        mo.restore_legacy(self.data)

        self.assertTrue((self.data / "objects/.minio.sys/format.json").is_file())
        aside = self.data / mo.POST
        self.assertEqual((aside / "futureagi/later.txt").read_bytes(), b"later")
        self.assertTrue((self.data / mo.META_POST / "futureagi").is_dir())
        self.assertTrue((self.data / mo.VERSIONS_POST / "futureagi").is_dir())
        self.assertFalse(os.path.lexists(self.data / mo.VERSIONS))
        self.assertFalse((self.data / mo.LEGACY).exists())
        self.assertFalse((self.data / mo.WORKDIR).exists())
        self.assertTrue((self.data / mo.RESTORED / mo.DONE).is_file())
        # The next migration starts from the beginning.
        self.assertEqual(self.preflight()["status"], "copy")

    def test_a_second_restore_keeps_both_copies(self):
        make_minio_tree(self.data)
        for _ in range(2):
            make_copy(self.data)
            mo.swap(self.data)
            mo.restore_legacy(self.data)

        self.assertTrue((self.data / mo.POST).is_dir())
        self.assertTrue((self.data / f"{mo.POST}.2").is_dir())
        self.assertTrue((self.data / f"{mo.RESTORED}.2").is_dir())

    def test_restore_without_a_finished_migration_is_refused(self):
        make_minio_tree(self.data)
        with self.assertRaises(mo.Refusal):
            mo.restore_legacy(self.data)
        self.assertTrue((self.data / mo.OBJECTS / ".minio.sys").is_dir())

    def test_remove_legacy_deletes_only_the_minio_tree_after_a_migration(self):
        make_minio_tree(self.data)
        with self.assertRaises(mo.Refusal):
            mo.remove_legacy(self.data)
        make_copy(self.data)
        mo.swap(self.data)

        mo.remove_legacy(self.data)
        mo.remove_legacy(self.data)

        self.assertFalse((self.data / mo.LEGACY).exists())
        self.assertTrue((self.data / "objects/futureagi/small.txt").is_file())
        self.assertIn("is removed already", self.stderr.getvalue())
        with self.assertRaises(mo.Refusal):
            mo.restore_legacy(self.data)


class RerunAndDriftTests(QuietTestCase):
    """A copy that is complete but not swapped in is checked against the old
    store again by every run, and the swap refuses when MinIO's files changed
    after that check."""

    def setUp(self):
        super().setUp()
        stub = Path(self.enterContext(tempfile.TemporaryDirectory())) / "versitygw"
        stub.write_text("#!/bin/sh\n")
        stub.chmod(0o755)
        self.versitygw = str(stub)

    def status(self, data: Path | None = None) -> str:
        return mo.preflight(data or self.data, versitygw=self.versitygw)["status"]

    def test_a_rerun_copies_what_changed_and_drops_what_was_deleted(self):
        src, dst = source_store(), FakeStore()
        mo.run_copy(src, dst, self.data, run="run-1")
        puts = dst.puts
        # The release you came from ran between the two runs.
        src.add("futureagi", "small.txt", b"HELLO", "text/plain")
        src.add("futureagi", "added.txt", b"new object", "text/plain")
        del src.objects["futureagi"]["empty.bin"]

        counts = mo.run_copy(src, dst, self.data, run="run-2")

        self.assertEqual(counts, {"futureagi": 6, "other": 1})
        self.assertEqual(dst.puts, puts + 2)
        self.assertEqual(dst.objects["futureagi"]["small.txt"][0], b"HELLO")
        self.assertEqual(dst.objects["futureagi"]["added.txt"][0], b"new object")
        self.assertNotIn("empty.bin", dst.objects["futureagi"])
        rows = {(row["bucket"], row["key"]): row for row in self.manifest_rows()}
        self.assertEqual(rows[("futureagi", "small.txt")]["src_etag"], etag(b"HELLO"))
        self.assertIn(("futureagi", "added.txt"), rows)
        self.assertNotIn(("futureagi", "empty.bin"), rows)
        state = mo.read_state(self.data)
        self.assertEqual((state["phase"], state["copied_run"]), ("copied", "run-2"))

    def test_a_change_during_the_copy_keeps_the_copy_from_the_swap(self):
        src, dst = source_store(), FakeStore()
        plans = mo.scan(src, latest_only=False)
        # Written after the listing the copy works from.
        src.add("futureagi", "small.txt", b"HELLO", "text/plain")

        with self.assertRaises(mo.MigrationError) as stopped:
            mo.run_copy(src, dst, self.data, plans=plans, run="run-1")

        message = str(stopped.exception)
        self.assertIn("the old store changed while it was copied", message)
        self.assertIn("bucket futureagi: 1 objects written: 'small.txt'", message)
        self.assertIn("lifecycle rule", message)
        state = mo.read_state(self.data)
        self.assertEqual(state["phase"], "copy-failed")
        self.assertNotIn("copied_run", state)
        with self.assertRaises(mo.Refusal):
            mo.swap(self.data, run="run-1")

    def test_the_swap_refuses_minio_files_changed_after_the_check(self):
        def added(data):
            (data / "objects/futureagi/added.txt").mkdir()
            (data / "objects/futureagi/added.txt/xl.meta").write_bytes(b"x" * 10)

        def deleted(data):
            shutil.rmtree(data / "objects/futureagi/small.txt")

        def rewritten(data):
            meta = data / "objects/futureagi/small.txt/xl.meta"
            meta.write_bytes(b"y" * 1000)
            os.utime(meta, ns=(1, 1))

        for change in (added, deleted, rewritten):
            with self.subTest(change.__name__):
                data = Path(self.enterContext(tempfile.TemporaryDirectory()))
                make_minio_tree(data)
                make_copy(data, run="run-1")
                change(data)

                with self.assertRaises(mo.Refusal) as refused:
                    mo.swap(data, run="run-1")

                self.assertIn(
                    "changed after the copy was last checked", str(refused.exception)
                )
                self.assertTrue((data / mo.OBJECTS / mo.MINIO_FORMAT).is_file())
                self.assertTrue((data / mo.NEW / "futureagi/small.txt").is_file())
                self.assertFalse(os.path.lexists(data / mo.LEGACY))
                self.assertEqual(mo.read_state(data)["phase"], "copied")
                self.assertEqual(self.status(data), "copy")

    def test_minio_records_under_minio_sys_do_not_stop_the_swap(self):
        make_minio_tree(self.data)
        make_copy(self.data, run="run-1")
        (self.data / mo.OBJECTS / ".minio.sys" / "usage.bin").write_bytes(b"usage")

        mo.swap(self.data, run="run-1")

        self.assertTrue((self.data / mo.WORKDIR / mo.DONE).is_file())

    def test_a_copy_not_swapped_in_is_copied_again_until_a_rename_happened(self):
        make_minio_tree(self.data)
        make_copy(self.data, run="run-1")
        self.assertEqual(self.status(), "copy")
        # A swap that recorded its phase but renamed nothing.
        state = mo.read_state(self.data)
        state.update(phase="swapping", swap_steps=0)
        mo.write_state(self.data, state)
        self.assertEqual(self.status(), "copy")
        with self.assertRaises(mo.Refusal) as refused:
            mo.swap(self.data, run="run-2")
        self.assertIn("checked by an earlier run", str(refused.exception))
        self.assertTrue((self.data / mo.OBJECTS / mo.MINIO_FORMAT).is_file())
        # Once MinIO's tree is renamed, the swap goes on where it stopped.
        os.rename(self.data / mo.OBJECTS, self.data / mo.LEGACY)
        self.assertEqual(self.status(), "swap")

    def test_the_copy_runs_again_after_a_swap_that_renamed_nothing(self):
        src, dst = source_store(), FakeStore()
        mo.run_copy(src, dst, self.data, run="run-1")
        state = mo.read_state(self.data)
        state.update(phase="swapping", swap_steps=0)
        mo.write_state(self.data, state)
        src.add("futureagi", "added.txt", b"new object")

        counts = mo.run_copy(src, dst, self.data, run="run-2")

        self.assertEqual(counts["futureagi"], 7)
        state = mo.read_state(self.data)
        self.assertEqual((state["phase"], state["copied_run"]), ("copied", "run-2"))
        self.assertNotIn("swap_steps", state)
        # A swap that renamed something is finished, never copied over.
        (self.data / mo.LEGACY).mkdir()
        state.update(phase="swapping", swap_steps=1)
        mo.write_state(self.data, state)
        with self.assertRaises(mo.Refusal):
            mo.run_copy(src, dst, self.data, run="run-3")

    def test_the_swap_checks_the_free_space_again(self):
        make_minio_tree(self.data)
        make_copy(self.data, run="run-1")
        self.free.return_value = mo.SWAP_FREE - 1

        with self.assertRaises(mo.MigrationError) as stopped:
            mo.swap(self.data, run="run-1")

        self.assertIn(
            "not enough free space to put the copy in place", str(stopped.exception)
        )
        self.assertTrue((self.data / mo.OBJECTS / mo.MINIO_FORMAT).is_file())
        self.assertFalse(os.path.lexists(self.data / mo.LEGACY))
        self.assertEqual(mo.read_state(self.data)["phase"], "copied")

    def test_a_full_volume_stops_the_copy_and_a_rerun_continues(self):
        src, dst = source_store(), FakeStore()
        put = dst.put

        def put_until_full(bucket, key, reader, size, content_type, metadata):
            if dst.puts >= 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            put(bucket, key, reader, size, content_type, metadata)

        dst.put = put_until_full

        with self.assertRaises(mo.OutOfSpace) as stopped:
            mo.run_copy(src, dst, self.data, run="run-1")

        message = str(stopped.exception)
        self.assertIn("too little free space to go on with the copy", message)
        self.assertIn("nothing was swapped in", message)
        self.assertIn("it continues where it stopped", message)
        state = mo.read_state(self.data)
        self.assertEqual(state["phase"], "copy-failed")
        self.assertNotIn("copied_run", state)
        self.assertEqual(len(self.manifest_rows()), 2)
        dst.put = put

        counts = mo.run_copy(src, dst, self.data, run="run-2")

        self.assertEqual(counts, {"futureagi": 6, "other": 1})
        self.assertEqual(dst.puts, 7)
        self.assertEqual(mo.read_state(self.data)["phase"], "copied")

    def test_too_little_room_for_the_next_object_stops_before_it_is_written(self):
        src, dst = source_store(), FakeStore()
        self.free.return_value = mo.SWAP_FREE

        with self.assertRaises(mo.OutOfSpace):
            mo.run_copy(src, dst, self.data, run="run-1")

        self.assertEqual(dst.puts, 0)
        self.assertEqual(mo.read_state(self.data)["phase"], "copy-failed")

    def test_a_symbolic_link_in_place_of_a_new_tree_is_refused_before_writing(self):
        for name in (mo.NEW, mo.NEW_META, mo.WORKDIR):
            with self.subTest(name):
                data = Path(self.enterContext(tempfile.TemporaryDirectory()))
                elsewhere = Path(self.enterContext(tempfile.TemporaryDirectory()))
                make_minio_tree(data)
                (data / name).symlink_to(elsewhere)

                with self.assertRaises(mo.Refusal) as refused:
                    mo.preflight(data, versitygw=self.versitygw)
                self.assertIn("is a symbolic link", str(refused.exception))
                with self.assertRaises(mo.Refusal):
                    if name == mo.WORKDIR:
                        mo.take_lock(data, "run-1", "host", 1)
                    else:
                        mo.prepare_target(
                            data, "a", "b", uid=os.getuid(), gid=os.getgid()
                        )

                self.assertEqual(list(elsewhere.iterdir()), [])
                for other in {mo.NEW, mo.NEW_META, mo.WORKDIR} - {name}:
                    self.assertFalse(os.path.lexists(data / other))

    def test_restore_legacy_undoes_a_swap_that_stopped_part_way(self):
        # (renames done, whether the state file has the last one)
        cases = ((1, True), (1, False), (2, True), (3, False), (4, True))
        for steps, recorded in cases:
            with self.subTest(steps=steps, recorded=recorded):
                data = Path(self.enterContext(tempfile.TemporaryDirectory()))
                make_minio_tree(data)
                (data / mo.META).mkdir()
                make_copy(data, run="run-1")
                state = mo.read_state(data)
                state["phase"] = "swapping"
                mo.write_state(data, state)
                done = steps if recorded else steps - 1
                mo.run_renames(data, mo.SWAP_STEPS[:done], state, "swap_steps")
                if not recorded:
                    source, target, _ = mo.SWAP_STEPS[steps - 1]
                    os.rename(data / source, data / target)

                mo.restore_legacy(data)

                self.assertTrue((data / mo.OBJECTS / mo.MINIO_FORMAT).is_file())
                self.assertTrue((data / mo.NEW / "futureagi/small.txt").is_file())
                self.assertTrue((data / mo.NEW_META / "futureagi").is_dir())
                self.assertTrue((data / mo.META).is_dir())
                for gone in (mo.LEGACY, mo.META_PRE):
                    self.assertFalse(os.path.lexists(data / gone))
                state = mo.read_state(data)
                self.assertEqual(state["phase"], "stopped")
                self.assertNotIn("swap_steps", state)
                self.assertEqual(self.status(data), "copy")
        self.assertIn(
            "the swap that stopped part way is undone", self.stderr.getvalue()
        )

    def test_restore_legacy_resumes_after_crash_mid_undo_swap(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        make_minio_tree(data)
        (data / mo.META).mkdir()
        make_copy(data, run="run-1")
        state = mo.read_state(data)
        state["phase"] = "swapping"
        mo.write_state(data, state)
        # Complete first two swap renames: objects -> legacy, objects-new -> objects.
        mo.run_renames(data, mo.SWAP_STEPS[:2], state, "swap_steps")
        # Simulate crash partway through undo_swap after undoing step 1 (objects -> objects-new)
        # while objects -> legacy is still not undone yet.
        os.rename(data / mo.OBJECTS, data / mo.NEW)
        state["phase"] = "undoing-swap"
        state["swap_steps"] = 1
        mo.write_state(data, state)

        with self.assertRaises(mo.Refusal) as refused:
            mo.preflight(data, versitygw=self.versitygw)
        self.assertIn("--restore-legacy", str(refused.exception))

        mo.restore_legacy(data)

        self.assertTrue((data / mo.OBJECTS / mo.MINIO_FORMAT).is_file())
        self.assertTrue((data / mo.NEW / "futureagi/small.txt").is_file())
        self.assertFalse(os.path.lexists(data / mo.LEGACY))
        self.assertEqual(mo.read_state(data)["phase"], "stopped")
        self.assertEqual(self.status(data), "copy")

    def test_swap_resumes_after_crash_with_phase_done_before_done_file(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        make_minio_tree(data)
        (data / mo.META).mkdir()
        make_copy(data, run="run-1")
        state = mo.read_state(data)
        state["phase"] = "swapping"
        mo.write_state(data, state)
        mo.run_renames(data, mo.SWAP_STEPS, state, "swap_steps")
        # Simulate a legacy/interrupted state where phase="done" was persisted
        # without the DONE marker file.
        state["phase"] = "done"
        mo.write_state(data, state)

        self.assertEqual(self.status(data), "swap")
        with self.assertRaises(mo.Refusal):
            mo.remove_legacy(data)

        mo.swap(data, run="run-2")

        self.assertTrue((data / mo.WORKDIR / mo.DONE).is_file())
        self.assertEqual(self.status(data), "done")


class LockTests(QuietTestCase):
    def lock_path(self) -> Path:
        return self.data / mo.WORKDIR / mo.LOCK

    def main(self, *argv: str) -> tuple[int, str]:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = mo.main([*argv[:1], "--data", str(self.data), *argv[1:]])
        return code, stdout.getvalue()

    def test_one_run_at_a_time(self):
        mo.take_lock(self.data, "run-1", "host-a", 111)

        with self.assertRaises(mo.LockHeld) as held:
            mo.take_lock(self.data, "run-2", "host-b", 222)

        holder = held.exception.holder
        self.assertEqual(
            (holder["run"], holder["host"], holder["pid"]), ("run-1", "host-a", 111)
        )
        self.assertEqual(self.lock_path().stat().st_mode & 0o777, 0o600)
        mo.check_lock(self.data, "run-1")
        with self.assertRaises(mo.Refusal):
            mo.check_lock(self.data, "run-2")
        mo.release_lock(self.data, "run-2")  # not its lock: it stays
        self.assertTrue(self.lock_path().is_file())
        mo.release_lock(self.data, "run-1")
        self.assertFalse(os.path.lexists(self.data / mo.WORKDIR))
        mo.take_lock(self.data, "run-2", "host-b", 222)
        mo.check_lock(self.data, "run-2")

    def test_a_stale_lock_is_taken_over_only_from_the_run_named(self):
        mo.take_lock(self.data, "run-1", "host-a", 111)

        with self.assertRaises(mo.Refusal):
            mo.take_lock(self.data, "run-3", "host-a", 333, replace="run-2")
        self.assertEqual(mo.read_lock(self.data)["run"], "run-1")
        mo.take_lock(self.data, "run-3", "host-a", 333, replace="run-1")

        self.assertEqual(mo.read_lock(self.data)["run"], "run-3")
        self.assertIn("took over the lock of run run-1", self.stderr.getvalue())

    def test_a_refused_lock_names_its_holder_for_the_script(self):
        mo.take_lock(self.data, "run-1", "host-a", 111)

        code, out = self.main("lock", "--run", "run-2", "--host", "h", "--pid", "5")

        self.assertEqual(code, 3)
        for line in ("holder_run=run-1", "holder_host=host-a", "holder_pid=111"):
            self.assertIn(f"{line}\n", out)
        # A lock file that is not readable still names a holder.
        self.lock_path().write_text("{", encoding="utf-8")
        code, out = self.main("lock", "--run", "run-2", "--host", "h", "--pid", "5")
        self.assertEqual((code, out), (3, "holder_run=unknown\n"))

    def test_writing_subcommands_need_the_lock(self):
        make_minio_tree(self.data)

        code, _ = self.main("prepare-target", "--run", "run-1")

        self.assertEqual(code, 3)
        self.assertIn("does not hold", self.stderr.getvalue())
        self.assertFalse(os.path.lexists(self.data / mo.NEW))
        mo.take_lock(self.data, "run-1", "host-a", 111)
        mo.release_lock(self.data, force=True)
        self.assertFalse(self.lock_path().exists())


# A stand-in for docker in the script's functions: it records its arguments to
# $FAKE_DOCKER_LOG and answers as the test sets it up.
FAKE_DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$*" in
  "compose stop app") exit 0 ;;
  "compose ps --status running -q app")
    [ -z "${FAKE_APP_ID:-}" ] || echo "$FAKE_APP_ID"
    exit 0 ;;
  "ps -q --filter volume="*)
    [ -z "${FAKE_VOLUME_USERS:-}" ] || echo "$FAKE_VOLUME_USERS"
    exit 0 ;;
  "ps -q --filter label="*) exit 0 ;;
  "logs "*)
    printf '%s\n' "API: http://minio:9000" "MINIO_ROOT_PASSWORD=fake-password-value" \
      "Access Key: FAKEACCESSKEY01" "secret_key=fake-secret-value" "Status: ready"
    exit 0 ;;
  "run "*" lock "*"--replace "*) exit 0 ;;
  "run "*" lock "*)
    printf 'holder_run=old-run\nholder_host=%s\nholder_pid=%s\n' \
      "${FAKE_HOLDER_HOST:-}" "${FAKE_HOLDER_PID:-}"
    exit 3 ;;
esac
exit 1
"""


@unittest.skipUnless(shutil.which("bash"), "bash unavailable")
class ScriptFunctionTests(unittest.TestCase):
    """deploy/standalone/migrate-object-store sourced (it returns before its
    main section), with docker replaced by FAKE_DOCKER."""

    def run_functions(self, body: str, **env: str) -> subprocess.CompletedProcess:
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stubs = work / "bin"
        stubs.mkdir()
        (stubs / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
        (stubs / "docker").chmod(0o755)
        self.docker_log = work / "docker.log"
        environ = {
            **os.environ,
            "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "FAKE_DOCKER_LOG": str(self.docker_log),
            **env,
        }
        probe = (
            'source "$1"; project_dir=$2; WORK=$2; VOLUME=fagi_app-data;'
            " HOST=testhost; RUN_ID=run-new; " + body
        )
        return subprocess.run(
            ["bash", "-c", probe, "bash", str(SCRIPT), str(work)],
            env=environ,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def docker_calls(self) -> str:
        return self.docker_log.read_text(encoding="utf-8")

    def test_a_running_app_or_volume_user_is_refused(self):
        body = 'check_idle "before the swap" 3 "Stop them."; echo idle'
        for env in ({"FAKE_APP_ID": "abc123"}, {"FAKE_VOLUME_USERS": "def456"}):
            with self.subTest(env):
                result = self.run_functions(body, **env)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                running = next(iter(env.values()))
                self.assertIn(
                    f"before the swap: the app container or other containers run on"
                    f" fagi_app-data ({running})",
                    result.stderr,
                )
                self.assertIn("Stop them.", result.stderr)
        result = self.run_functions(body)
        self.assertEqual((result.returncode, result.stdout), (0, "idle\n"))

    def test_an_app_that_keeps_running_after_the_stop_is_refused(self):
        result = self.run_functions("stop_app; echo stopped", FAKE_APP_ID="abc123")

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("after stopping the app:", result.stderr)
        self.assertIn("compose stop app\n", self.docker_calls())

    def test_the_migration_checks_the_app_again_right_before_the_swap(self):
        script = SCRIPT.read_text(encoding="utf-8")
        migrate = script.split("\nmigrate() {\n", 1)[1].split("\n}\n", 1)[0]
        stop = migrate.index('docker stop -t 30 "$SOURCE" "$TARGET"')
        check = migrate.index('check_idle "before the swap" 3 ')
        swap = migrate.index("rw swap --data /data", check)
        self.assertLess(stop, check)
        self.assertLess(check, swap)
        self.assertEqual(migrate.count("rw swap --data /data"), 2)
        self.assertLess(
            migrate.index("stop_app"), migrate.index("rw swap --data /data")
        )

    def test_the_lock_of_a_run_that_is_gone_is_taken_over(self):
        body = (
            'sh -c "exit 0" & gone=$!; wait "$gone" || true;'
            " export FAKE_HOLDER_PID=$gone;"
            ' take_lock image; echo "locked $LOCK_IMAGE"'
        )

        result = self.run_functions(body, FAKE_HOLDER_HOST="testhost")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "locked image\n")
        self.assertIn("taking its lock over", result.stderr)
        self.assertIn("--replace old-run", self.docker_calls())

    def test_a_lock_held_by_a_live_run_or_another_host_is_refused(self):
        cases = {
            "live process": ("export FAKE_HOLDER_PID=$$;", "testhost"),
            "another host": (
                'sh -c "exit 0" & gone=$!; wait "$gone" || true;'
                " export FAKE_HOLDER_PID=$gone;",
                "otherhost",
            ),
        }
        for name, (setup, host) in cases.items():
            with self.subTest(name):
                result = self.run_functions(
                    setup + " take_lock image; echo locked", FAKE_HOLDER_HOST=host
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("--break-lock --image image", result.stderr)
                self.assertNotIn("--replace", self.docker_calls())

    def test_container_logs_are_shown_without_credentials(self):
        result = self.run_functions("show_logs fagi-objmig-1-source")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("  API: http://minio:9000\n", result.stderr)
        self.assertIn("  Status: ready\n", result.stderr)
        for value in ("fake-password-value", "FAKEACCESSKEY01", "fake-secret-value"):
            self.assertNotIn(value, result.stderr)
        self.assertEqual(
            result.stderr.count("[a line naming a key or password is not shown]"), 3
        )

    def test_precheck_runs_before_stop_app_and_leaves_app_running_on_refusal(self):
        script = SCRIPT.read_text(encoding="utf-8")
        migrate = script.split("\nmigrate() {\n", 1)[1].split("\n}\n", 1)[0]
        copy_path = migrate.split("\n  esac\n", 1)[1]
        self.assertLess(
            copy_path.index("precheck_running_app"), copy_path.index("stop_app")
        )
        body = (
            'to_image=futureagi/standalone:v1.69.0; SCAN=fagi-objmig-test-scan; latest_only=""; '
            'precheck_running_app abc123 "deploy/standalone/migrate-object-store --to-image futureagi/standalone:v1.69.0 --latest-only"; '
            "echo continued"
        )
        # Simulate health probe returning 0 and scan --check-only returning 3.
        result = self.run_functions(
            "docker() {\n"
            '  printf "%s\\n" "$*" >> "$FAKE_DOCKER_LOG"\n'
            '  case "$*" in\n'
            '    *"/minio/health/live"*) return 0 ;;\n'
            '    *" scan --check-only "*) return 3 ;;\n'
            "  esac\n"
            "  return 1\n"
            "}; " + body
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("app container is still running", result.stderr)
        self.assertNotIn("compose stop app", self.docker_calls())

    def test_cleanup_restarts_app_only_when_stopped_by_migration_before_swap(self):
        script = SCRIPT.read_text(encoding="utf-8")
        cleanup_fn = script.split("\ncleanup() {\n", 1)[1].split("\n}\n", 1)[0]
        self.assertIn(
            '[ -n "$app_stopped_by_us" ] && [ -z "$swap_reached" ]', cleanup_fn
        )
        self.assertIn("compose start app", cleanup_fn)
        migrate = script.split("\nmigrate() {\n", 1)[1].split("\n}\n", 1)[0]
        copy_path = migrate.split("\n  esac\n", 1)[1]
        self.assertLess(
            copy_path.index("swap_reached=1"),
            copy_path.index('tool "$to_image" rw swap'),
        )


def compose_config() -> dict:
    return {
        "name": "futureagi",
        "services": {
            "app": {
                "image": "futureagi/standalone:v1.67.0",
                "environment": {
                    "STORAGE_BACKEND": "minio",
                    "STORAGE_BUNDLED": "true",
                    "MINIO_ROOT_USER": "futureagi",
                    "MINIO_ROOT_PASSWORD": "store-password-value",
                    "OTEL_ENABLED": None,
                },
                "volumes": [
                    {"type": "volume", "source": "app-data", "target": "/data"},
                    {
                        "type": "bind",
                        "source": "/srv/futureagi/agentcc.yaml",
                        "target": "/etc/futureagi/secrets/agentcc.yaml",
                        "read_only": True,
                    },
                ],
            },
            "postgres": {"image": "postgres:16"},
        },
        "volumes": {
            "app-data": {"name": "futureagi_app-data"},
            "postgres-data": {"name": "futureagi_postgres-data"},
        },
    }


def old_keys(user="futureagi", password="store-password-value") -> dict:
    """docker compose config of the script's old-keys file, resolved."""
    environment = {"MINIO_ROOT_USER": user, "MINIO_ROOT_PASSWORD": password}
    return {
        "name": "keys",
        "services": {"keys": {"image": "scratch", "environment": environment}},
    }


class ComposeFactsTests(unittest.TestCase):
    def test_the_volume_and_the_store_credentials(self):
        facts, credentials = mo.compose_facts(compose_config(), old_keys())

        self.assertEqual(
            facts,
            {
                "project": "futureagi",
                "volume": "futureagi_app-data",
                "image": "futureagi/standalone:v1.67.0",
            },
        )
        self.assertEqual(
            credentials,
            {
                "MINIO_ROOT_USER": "futureagi",
                "MINIO_ROOT_PASSWORD": "store-password-value",
                "ROOT_ACCESS_KEY_ID": "futureagi",
                "ROOT_SECRET_ACCESS_KEY": "store-password-value",
            },
        )

    def test_the_old_store_keeps_the_keys_it_was_created_with(self):
        # The app service of this release may carry other keys (generated for
        # the new store); the old MinIO gets the old release's resolved ones.
        config = compose_config()
        config["services"]["app"]["environment"].update(
            MINIO_ROOT_USER="GENERATEDACCESSKEY0123",
            MINIO_ROOT_PASSWORD="generatedsecretkey0123456789",
            S3_ACCESS_KEY="GENERATEDACCESSKEY0123",
            S3_SECRET_KEY="generatedsecretkey0123456789",
        )
        cases = {
            "set in .env": (old_keys("olduser", "oldpass"), ("olduser", "oldpass")),
            "placeholder": (
                old_keys(password="CHANGEME-set-by-bin-install"),
                ("futureagi", "CHANGEME-set-by-bin-install"),
            ),
            "compose defaults": (
                old_keys("futureagi", "futureagi"),
                ("futureagi", "futureagi"),
            ),
            "nothing resolved": ({"services": {}}, ("futureagi", "futureagi")),
        }
        for name, (keys, (user, password)) in cases.items():
            with self.subTest(name):
                credentials = mo.compose_facts(config, keys)[1]
                self.assertEqual(
                    credentials,
                    {
                        "MINIO_ROOT_USER": user,
                        "MINIO_ROOT_PASSWORD": password,
                        "ROOT_ACCESS_KEY_ID": user,
                        "ROOT_SECRET_ACCESS_KEY": password,
                    },
                )

    def test_the_script_resolves_the_old_releases_credential_lines(self):
        script = SCRIPT.read_text(encoding="utf-8")
        body = script.split("\nold_store_keys() {\n", 1)[1].split("\n}\n", 1)[0]
        for line in (
            "'      MINIO_ROOT_USER: ${MINIO_ROOT_USER:-futureagi}'",
            "'      MINIO_ROOT_PASSWORD: ${MINIO_ROOT_PASSWORD:-futureagi}'",
        ):
            self.assertIn(line, body)
        self.assertIn('--project-directory "$project_dir"', body)
        self.assertIn('--old-keys "$WORK/old-keys.json"', script)
        # Never the app container's environment.
        for reader in ("docker exec", "compose exec", "Config.Env"):
            self.assertNotIn(reader, script)

    def test_a_volume_without_a_name_is_named_after_the_project(self):
        config = compose_config()
        config["volumes"]["app-data"] = None
        self.assertEqual(
            mo.compose_facts(config, old_keys())[0]["volume"], "futureagi_app-data"
        )

    def test_what_is_not_the_bundled_store_on_the_default_volume_is_refused(self):
        def app(config):
            return config["services"]["app"]

        cases = {
            "no app service": lambda c: c["services"].pop("app"),
            "external storage": lambda c: app(c)["environment"].update(
                STORAGE_BACKEND="s3"
            ),
            "not bundled": lambda c: app(c)["environment"].update(
                STORAGE_BUNDLED="false"
            ),
            "compression": lambda c: app(c)["environment"].update(
                MINIO_COMPRESSION_ENABLE="on"
            ),
            "kms": lambda c: app(c)["environment"].update(MINIO_KMS_SECRET_KEY="k"),
            "external volume": lambda c: c["volumes"]["app-data"].update(external=True),
            "driver options": lambda c: c["volumes"]["app-data"].update(
                driver_opts={"type": "nfs"}
            ),
            "bind mount": lambda c: app(c)["volumes"][0].update(
                type="bind", source="/srv/data"
            ),
        }
        for name, change in cases.items():
            with self.subTest(name):
                config = compose_config()
                change(config)
                with self.assertRaises(mo.Refusal):
                    mo.compose_facts(config, old_keys())
        with self.subTest("line break"), self.assertRaises(mo.Refusal):
            mo.compose_facts(compose_config(), old_keys(password="two\nlines"))

    def test_the_env_file_is_private_and_never_overwritten(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.env"

        mo.write_env_file(path, {"A": "1", "B": "x=y"})

        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text(), "A=1\nB=x=y\n")
        with self.assertRaises(FileExistsError):
            mo.write_env_file(path, {"A": "2"})

    def compose_facts_args(self, work: Path, env_out: Path) -> list[str]:
        keys = work / "old-keys.json"
        keys.write_text(json.dumps(old_keys()), encoding="utf-8")
        return ["compose-facts", "--env-out", str(env_out), "--old-keys", str(keys)]

    def test_the_command_prints_the_volume_but_never_a_credential(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env_out = work / "store.env"
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = io.StringIO(json.dumps(compose_config()))
        with (
            mock.patch.object(sys, "stdin", stdin),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = mo.main(self.compose_facts_args(work, env_out))

        self.assertEqual(code, 0)
        self.assertIn("volume=futureagi_app-data\n", stdout.getvalue())
        self.assertNotIn("store-password-value", stdout.getvalue() + stderr.getvalue())
        self.assertIn("MINIO_ROOT_PASSWORD=store-password-value\n", env_out.read_text())

    def test_a_refusal_exits_3(self):
        config = compose_config()
        config["services"]["app"]["environment"]["STORAGE_BACKEND"] = "s3"
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env_out = work / "store.env"
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(config))),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            code = mo.main(self.compose_facts_args(work, env_out))

        self.assertEqual(code, 3)
        self.assertIn("there is nothing to migrate", stderr.getvalue())
        self.assertFalse(env_out.exists())


class WiringTests(unittest.TestCase):
    def test_the_operator_script_runs_the_copier_the_image_ships(self):
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertEqual(script.splitlines()[0], "#!/usr/bin/env bash")
        self.assertIn("\nset -euo pipefail\n", script)
        self.assertIn("COPIER=/opt/futureagi/bin/migrate_objects.py\n", script)
        self.assertIn('COPIER_HOST="$SCRIPT_DIR/bin/migrate_objects.py"', script)
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY bin/ /opt/futureagi/bin/", dockerfile)
        self.assertTrue(COPIER.is_file())

    def test_the_new_store_runs_as_supervisord_runs_it(self):
        script = SCRIPT.read_text(encoding="utf-8")
        conf = (STANDALONE / "supervisord.conf").read_text(encoding="utf-8")
        for flag in ("--allow-any-region", "--health /minio/health/live"):
            self.assertIn(flag, conf)
            self.assertIn(flag, script)
        self.assertIn(
            "posix --sidecar /data/objects-meta --versioning-dir /data/objects-versions"
            " /data/objects\n",
            conf,
        )
        self.assertIn("posix --sidecar /data/objects-v2-meta /data/objects-v2 ", script)
        self.assertIn('--user "$OBJECTS_USER"', script)
        self.assertIn("OBJECTS_USER=18061:18061\n", script)
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("useradd --system --uid 18061 --gid objects", dockerfile)

    def test_the_old_store_is_the_pinned_minio_release(self):
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("MINIO_RELEASE=RELEASE.2025-10-15T17-29-55Z\n", script)
        self.assertRegex(
            script,
            r"MINIO_IMAGE=ghcr\.io/coollabsio/minio:\$\{MINIO_RELEASE\}"
            r"@sha256:[0-9a-f]{64}\n",
        )

    def test_the_guard_names_the_script(self):
        guard = (STANDALONE / "bin" / "objects-store").read_text(encoding="utf-8")
        self.assertIn("run deploy/standalone/migrate-object-store", guard)
        self.assertTrue(SCRIPT.is_file())

    def test_the_upgrade_note_shows_the_guard_message_and_the_commands(self):
        installation = (ROOT / "INSTALLATION.md").read_text(encoding="utf-8")
        upgrading = installation.split("\n## Upgrading\n", 1)[1].split("\n## ", 1)[0]
        guard = (STANDALONE / "bin" / "objects-store").read_text(encoding="utf-8")
        logged = guard.split('echo "object storage: ', 1)[1].split('" >&2', 1)[0]
        message = "object storage: " + logged.replace("${root}", "/data/objects")
        self.assertIn(f"\n{message}\n", upgrading)
        for option in ("--to-image", "--restore-legacy", "--remove-legacy"):
            self.assertIn(f"deploy/standalone/migrate-object-store {option}", upgrading)
        # One line naming the script and the failing health check.
        self.assertNotIn("\n", message)
        self.assertIn("health check (it probes :9005)", message)
        rehearsal = REHEARSAL.read_text(encoding="utf-8")
        self.assertIn(f'\nGUARD_MESSAGE="{message}"\n', rehearsal)

    def test_install_smoke_rehearses_only_in_the_standalone_install_job(self):
        self.assertTrue(REHEARSAL.is_file())
        smoke = SMOKE.read_text(encoding="utf-8")
        self.assertIn('[ "${GITHUB_JOB:-}" = standalone-install ]', smoke)
        self.assertIn("deploy/tests/standalone_object_migration_rehearsal.sh", smoke)

    @unittest.skipUnless(shutil.which("bash"), "bash unavailable")
    def test_sourcing_install_smoke_elsewhere_runs_no_rehearsal(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = work / "docker-called"
        docker = work / "docker"
        docker.write_text(f'#!/bin/sh\necho "$@" >> "{record}"\nexit 1\n')
        docker.chmod(0o755)
        for job, setting in (
            ("standalone-unit", ""),
            ("", ""),
            ("standalone-install", "skip"),
        ):
            with self.subTest(job=job, setting=setting):
                env = {
                    **os.environ,
                    "PATH": f"{work}{os.pathsep}{os.environ.get('PATH', '')}",
                    "GITHUB_JOB": job,
                    "FAGI_OBJECT_MIGRATION_REHEARSAL": setting,
                }
                result = subprocess.run(
                    ["bash", "-c", '. "$0" && echo sourced', str(SMOKE)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "sourced\n")
                self.assertFalse(record.exists())

    def test_private_prefixes_match_storage_client(self):
        storage_client = ROOT / "futureagi" / "tfc" / "utils" / "storage_client.py"
        tree = ast.parse(storage_client.read_text(encoding="utf-8"))
        found = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "PRIVATE_PREFIXES":
                        found = ast.literal_eval(node.value)
        self.assertIsNotNone(found)
        self.assertEqual(mo.PRIVATE_PREFIXES, found)

    def test_scan_check_only_does_not_require_lock_or_write_data(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = source_store()
        src.versioning_status["futureagi"] = "Enabled"
        src.version_histories["futureagi"] = (1, 0, ["small.txt"])
        stderr = io.StringIO()
        with (
            mock.patch.object(mo, "wait_ready"),
            mock.patch.object(mo, "MinioStore", return_value=src),
            mock.patch.dict(
                os.environ,
                {"MINIO_ROOT_USER": "u", "MINIO_ROOT_PASSWORD": "p"},
            ),
            contextlib.redirect_stderr(stderr),
        ):
            code = mo.main(
                [
                    "scan",
                    "--check-only",
                    "--data",
                    str(data),
                    "--src",
                    "127.0.0.1:9005",
                    "--retry-command",
                    "deploy/standalone/migrate-object-store --to-image img --latest-only",
                ]
            )
        self.assertEqual(code, 3)
        self.assertIn(
            "1 older version that --latest-only would drop", stderr.getvalue()
        )
        self.assertIn(
            "deploy/standalone/migrate-object-store --to-image img --latest-only",
            stderr.getvalue(),
        )
        self.assertFalse((data / mo.WORKDIR).exists())

    def test_install_scripts_wire_legacy_object_store_guard_before_compose_up(self):
        install_sh = (ROOT / "bin" / "install").read_text(encoding="utf-8")
        self.assertIn('. "$ROOT/bin/lib/object-store.sh"', install_sh)
        self.assertLess(
            install_sh.index("check_standalone_legacy_object_store"),
            install_sh.index("if ! $DC up -d; then"),
        )
        install_ps1 = (ROOT / "bin" / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("Join-Path $PSScriptRoot 'lib/object-store.ps1'", install_ps1)
        self.assertLess(
            install_ps1.index("Assert-StandaloneLegacyObjectStore"),
            install_ps1.index("Invoke-Compose up -d"),
        )


@unittest.skipUnless(shutil.which("bash"), "bash unavailable")
class InstallObjectStoreGuardTests(unittest.TestCase):
    """bin/lib/object-store.sh checked with fake docker shims."""

    def run_guard(
        self,
        *,
        compose_yaml: str,
        volume_inspect_rc: int = 0,
        volume_inspect_err: str = "",
        probe_rc: int = 0,
        probe_out: str = "status=nothing\n",
        probe_err: str = "",
        image_env: str = "STORAGE_BUNDLED_SERVER=versitygw\n",
        app_image: str = "futureagi/standalone:v1.69.0",
    ) -> tuple[subprocess.CompletedProcess, str]:
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stubs = work / "bin"
        stubs.mkdir()
        log_file = work / "docker.log"
        compose_file = work / "compose.yml"
        compose_file.write_text(compose_yaml, encoding="utf-8")
        probe_out_f = work / "probe.out"
        probe_err_f = work / "probe.err"
        image_env_f = work / "image.env"
        probe_out_f.write_text(probe_out, encoding="utf-8")
        probe_err_f.write_text(probe_err, encoding="utf-8")
        image_env_f.write_text(image_env, encoding="utf-8")

        fake_docker = stubs / "docker"
        fake_docker.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{log_file}"\n'
            'case "$*" in\n'
            f'  "compose config") cat "{compose_file}"; exit 0 ;;\n'
            '  "volume inspect "*)\n'
            f'    if [ "{volume_inspect_rc}" -ne 0 ]; then\n'
            f'      printf "%s\\n" "{volume_inspect_err}" >&2\n'
            f"      exit {volume_inspect_rc}\n"
            "    fi\n"
            '    echo "futureagi_app-data"\n'
            "    exit 0 ;;\n"
            '  "image inspect "*)\n'
            f'    cat "{image_env_f}"; exit 0 ;;\n'
            '  "run "*)\n'
            f'    cat "{probe_out_f}"\n'
            f'    cat "{probe_err_f}" >&2\n'
            f"    exit {probe_rc} ;;\n"
            "esac\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_docker.chmod(0o755)

        lib = ROOT / "bin" / "lib" / "object-store.sh"
        driver = (
            "set -euo pipefail; "
            f'ROOT="{ROOT}"; DC="docker compose"; '
            'say() { printf "%s\\n" "$*"; }; '
            'die() { printf "DIE: %s\\n" "$*" >&2; exit 1; }; '
            f'. "{lib}"; '
            f'check_standalone_legacy_object_store "{app_image}" "futureagi" "./bin/install"; '
            "echo OK"
        )
        result = subprocess.run(
            ["bash", "-c", driver],
            env={
                **os.environ,
                "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        calls = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
        return result, calls

    BUNDLED_COMPOSE = (
        "services:\n"
        "  app:\n"
        "    image: futureagi/standalone:v1.69.0\n"
        "    environment:\n"
        "      STORAGE_BACKEND: minio\n"
        '      STORAGE_BUNDLED: "true"\n'
        "volumes:\n"
        "  app-data:\n"
        "    name: futureagi_app-data\n"
    )

    def test_fresh_install_without_volume_skips_probe_and_succeeds(self):
        res, calls = self.run_guard(
            compose_yaml=self.BUNDLED_COMPOSE,
            volume_inspect_rc=1,
            volume_inspect_err="Error response from daemon: get futureagi_app-data: no such volume",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("OK", res.stdout)
        self.assertNotIn("run ", calls)

    def test_already_migrated_or_empty_volume_succeeds(self):
        for status in ("nothing", "done"):
            with self.subTest(status=status):
                res, calls = self.run_guard(
                    compose_yaml=self.BUNDLED_COMPOSE,
                    probe_rc=0,
                    probe_out=f"status={status}\n",
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("OK", res.stdout)
                self.assertIn("migrate_objects.py preflight --data /data", calls)

    def test_legacy_minio_or_partial_swap_stops_and_names_exact_command(self):
        for status, expected_phrase in (
            ("copy", "this release's object store does not serve them"),
            ("swap", "stopped part way through its swap"),
        ):
            with self.subTest(status=status):
                res, calls = self.run_guard(
                    compose_yaml=self.BUNDLED_COMPOSE,
                    probe_rc=0,
                    probe_out=f"status={status}\n",
                )
                self.assertEqual(res.returncode, 1)
                self.assertNotIn("OK", res.stdout)
                self.assertIn(expected_phrase, res.stderr)
                self.assertIn(
                    "deploy/standalone/migrate-object-store --to-image futureagi/standalone:v1.69.0",
                    res.stderr,
                )
                self.assertIn(
                    "changed nothing on the volume and restarted nothing", res.stderr
                )
                self.assertIn("readonly,volume-nocopy", calls)

    def test_external_storage_skips_probe_and_succeeds(self):
        external_compose = self.BUNDLED_COMPOSE.replace(
            "STORAGE_BACKEND: minio", "STORAGE_BACKEND: s3"
        )
        res, calls = self.run_guard(compose_yaml=external_compose)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("volume inspect", calls)

    def test_pre_versity_target_image_without_copier_succeeds(self):
        res, _ = self.run_guard(
            compose_yaml=self.BUNDLED_COMPOSE,
            probe_rc=2,
            probe_out="",
            probe_err="python: can't open file '/opt/futureagi/bin/migrate_objects.py': [Errno 2] No such file or directory\n",
            image_env="STORAGE_BACKEND=minio\n",
            app_image="futureagi/standalone:v1.68.0",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("OK", res.stdout)

    def test_probe_refusal_fails_closed(self):
        res, _ = self.run_guard(
            compose_yaml=self.BUNDLED_COMPOSE,
            probe_rc=3,
            probe_out="",
            probe_err="migrate-object-store: not enough free space on the volume\n",
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("not enough free space on the volume", res.stderr)
        self.assertIn(
            "deploy/standalone/migrate-object-store --to-image futureagi/standalone:v1.69.0",
            res.stderr,
        )


if __name__ == "__main__":
    unittest.main()
