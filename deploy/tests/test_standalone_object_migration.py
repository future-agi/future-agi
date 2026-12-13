"""The Standalone object store migration: the copier
(deploy/standalone/bin/migrate_objects.py) against in-memory stores and temp
directories, and how deploy/standalone/migrate-object-store and
scripts/install-smoke.sh call it. Standard library only; nothing here starts a
store or a container."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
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
        self.encrypted_buckets: set[str] = set()
        self.uploads: dict[str, int] = {}
        self.refuse_policies = False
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

    def default_encryption(self, bucket):
        return bucket in self.encrypted_buckets

    def policy(self, bucket):
        return self.policies.get(bucket)

    def set_policy(self, bucket, policy):
        if self.refuse_policies:
            raise mo.StoreError("MalformedPolicy", "policy has invalid condition")
        self.policies[bucket] = policy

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

    def test_a_policy_the_new_store_refuses_is_left_out_and_logged(self):
        src, dst = source_store(), FakeStore()
        dst.refuse_policies = True

        mo.run_copy(src, dst, self.data)

        self.assertEqual(dst.policies, {})
        policies = mo.read_state(self.data)["policies"]
        self.assertEqual(policies["futureagi"], "not copied")
        log = self.stderr.getvalue()
        self.assertIn("bucket futureagi: its access policy was not copied", log)
        self.assertIn("(MalformedPolicy)", log)
        self.assertIn("The app sets the bucket's policy itself", log)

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
        self.assertIn("no longer holds were removed", self.stderr.getvalue())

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

    def test_versioned_buckets_are_copied_only_with_latest_only(self):
        src, dst = source_store(), FakeStore()
        src.versioning_status["futureagi"] = "Enabled"

        with self.assertRaises(mo.Refusal) as refused:
            mo.run_copy(src, dst, self.data)

        self.assertIn("bucket futureagi: versioning is Enabled", str(refused.exception))
        self.assertIn("--latest-only", str(refused.exception))
        self.assertEqual(dst.objects, {})
        counts = mo.run_copy(src, dst, self.data, latest_only=True)
        self.assertEqual(counts["futureagi"], 6)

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


def make_minio_tree(data: Path) -> None:
    objects = data / mo.OBJECTS
    (objects / ".minio.sys").mkdir(parents=True)
    (objects / ".minio.sys" / "format.json").write_text('{"version":"1"}')
    (objects / "futureagi" / "small.txt").mkdir(parents=True)
    (objects / "futureagi" / "small.txt" / "xl.meta").write_bytes(b"x" * 1000)


def make_copy(data: Path) -> None:
    (data / mo.NEW / "futureagi").mkdir(parents=True)
    (data / mo.NEW / "futureagi" / "small.txt").write_bytes(b"hello")
    (data / mo.NEW_META / "futureagi").mkdir(parents=True)
    mo.write_state(data, {"phase": "copied", "buckets": {"futureagi": 1}})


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
        used = 1000 + len('{"version":"1"}')
        needed = mo.required_free_bytes(used)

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
        needed = mo.required_free_bytes(1000 + len('{"version":"1"}'))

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
        self.assertEqual(self.preflight(), {"status": "swap"})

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

        mo.restore_legacy(self.data)

        self.assertTrue((self.data / "objects/.minio.sys/format.json").is_file())
        aside = self.data / mo.POST
        self.assertEqual((aside / "futureagi/later.txt").read_bytes(), b"later")
        self.assertTrue((self.data / mo.META_POST / "futureagi").is_dir())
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


class ComposeFactsTests(unittest.TestCase):
    def test_the_volume_and_the_store_credentials(self):
        facts, credentials = mo.compose_facts(compose_config())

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

    def test_a_volume_without_a_name_is_named_after_the_project(self):
        config = compose_config()
        config["volumes"]["app-data"] = None
        self.assertEqual(mo.compose_facts(config)[0]["volume"], "futureagi_app-data")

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
            "line break": lambda c: app(c)["environment"].update(
                MINIO_ROOT_PASSWORD="two\nlines"
            ),
        }
        for name, change in cases.items():
            with self.subTest(name):
                config = compose_config()
                change(config)
                with self.assertRaises(mo.Refusal):
                    mo.compose_facts(config)

    def test_the_env_file_is_private_and_never_overwritten(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.env"

        mo.write_env_file(path, {"A": "1", "B": "x=y"})

        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text(), "A=1\nB=x=y\n")
        with self.assertRaises(FileExistsError):
            mo.write_env_file(path, {"A": "2"})

    def test_the_command_prints_the_volume_but_never_a_credential(self):
        env_out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.env"
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = io.StringIO(json.dumps(compose_config()))
        with (
            mock.patch.object(sys, "stdin", stdin),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = mo.main(["compose-facts", "--env-out", str(env_out)])

        self.assertEqual(code, 0)
        self.assertIn("volume=futureagi_app-data\n", stdout.getvalue())
        self.assertNotIn("store-password-value", stdout.getvalue() + stderr.getvalue())
        self.assertIn("MINIO_ROOT_PASSWORD=store-password-value\n", env_out.read_text())

    def test_a_refusal_exits_3(self):
        config = compose_config()
        config["services"]["app"]["environment"]["STORAGE_BACKEND"] = "s3"
        env_out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.env"
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(config))),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            code = mo.main(["compose-facts", "--env-out", str(env_out)])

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
        self.assertIn("posix --sidecar /data/objects-meta /data/objects\n", conf)
        self.assertIn("posix --sidecar /data/objects-v2-meta /data/objects-v2 ", script)
        self.assertIn('--user "$OBJECTS_USER"', script)
        self.assertIn("OBJECTS_USER=18061:18061\n", script)
        dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("--uid 18061 --user-group", dockerfile)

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


if __name__ == "__main__":
    unittest.main()
