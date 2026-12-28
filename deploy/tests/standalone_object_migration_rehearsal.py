"""Seeds, reads back and lists the objects of the object store migration
rehearsal (deploy/tests/standalone_object_migration_rehearsal.sh). It runs
inside containers of the Standalone images, with the minio client they ship:

  seed   writes the rehearsal's objects through the old release's own storage
         code (tfc.utils.storage_client.ensure_bucket creates the buckets and
         their policy) and records what the store serves for each one
  check  reads every seeded object back from a store: same sha256, size,
         content type and metadata; listings hold exactly the seeded keys; the
         bucket policy is the seeded one (or, with --policy same-or-absent,
         none at all)
  versions writes files with older versions and a deleted one into a bucket of
         their own, and records what the store serves
  mutate writes one object (--put) and deletes one (--delete) in the seeded
         bucket, and writes the seed record with both changes to --out
  tree   prints every path under a directory with its type, size, sha256,
         mode and owner, to compare a tree before and after a step; --strict
         adds the directory itself and every mtime

Credentials come from MINIO_ROOT_USER and MINIO_ROOT_PASSWORD; nothing prints
them.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MIB = 1 << 20
BUCKET = "futureagi"
BULK_BUCKET = "rehearsal-bulk"
VERSIONS_BUCKET = "rehearsal-versions"
TRANSFER_HEADERS = (
    "cache-control",
    "content-disposition",
    "content-encoding",
    "content-language",
)


def payload(name: str, size: int) -> bytes:
    """size bytes that depend on name, so every object differs."""
    block = hashlib.sha256(name.encode("utf-8")).digest() * 2048
    return (block * (size // len(block) + 1))[:size]


def wait_ready(endpoint: str, timeout: int = 180) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while True:
        try:
            with opener.open(f"http://{endpoint}/minio/health/live", timeout=5):
                return
        except OSError:
            if time.monotonic() > deadline:
                sys.exit(f"{endpoint} did not answer its health check")
            time.sleep(1)


def served(client, bucket: str, key: str) -> dict:
    """What the store serves for an object: sha256, size, type, metadata."""
    stat = client.stat_object(bucket, key)
    headers = {str(k).lower(): str(v) for k, v in (stat.metadata or {}).items()}
    response = client.get_object(bucket, key)
    try:
        digest, size = hashlib.sha256(), 0
        for chunk in response.stream(MIB):
            digest.update(chunk)
            size += len(chunk)
    finally:
        response.close()
        response.release_conn()
    # As the copier counts it: a header that is set, with a value.
    metadata = {
        name: value
        for name, value in sorted(headers.items())
        if value and (name in TRANSFER_HEADERS or name.startswith("x-amz-meta-"))
    }
    return {
        "sha256": digest.hexdigest(),
        "size": size,
        "listed_size": stat.size,
        "content_type": headers.get("content-type", ""),
        "metadata": metadata,
    }


def seed(endpoint: str, out: Path, bulk: int, app: str, large: bool) -> None:
    wait_ready(endpoint)
    os.environ.update(
        STORAGE_BACKEND="minio",
        STORAGE_BUNDLED="true",
        S3_ENDPOINT_URL=f"http://{endpoint}",
        MINIO_URL=f"http://{endpoint}",
        S3_ACCESS_KEY=os.environ["MINIO_ROOT_USER"],
        S3_SECRET_KEY=os.environ["MINIO_ROOT_PASSWORD"],
    )
    sys.path.insert(0, app)
    from tfc.utils import storage_client  # the old release's own code

    client = storage_client.get_storage_client()
    buckets = [BUCKET] + ([BULK_BUCKET] if bulk else [])
    for bucket in buckets:
        storage_client.ensure_bucket(client, bucket)

    def put(bucket, key, data, content_type="application/octet-stream", **kw):
        client.put_object(
            bucket, key, io.BytesIO(data), len(data), content_type=content_type, **kw
        )

    # Small objects sit inline in MinIO's xl.meta, larger ones in part files.
    put(BUCKET, "small.txt", payload("small", 1024), "text/plain")
    if large:
        # One PUT of 6 MiB and a multipart upload of two parts.
        large_data = payload("large", 6 * MIB)
        put(BUCKET, "uploads/large.bin", large_data, part_size=16 * MIB)
        multipart_data = payload("multi", 7 * MIB + 123)
        put(BUCKET, "uploads/multipart.bin", multipart_data, part_size=5 * MIB)
    put(BUCKET, "a/b/c/deep key.bin", payload("deep", 3000))
    unicode_key = "spaces and ünïcödé/文件 (1).txt"
    put(BUCKET, unicode_key, payload("unicode", 512), "text/plain")
    put(
        BUCKET,
        "with-metadata.json",
        b'{"seeded": true}\n',
        "application/json",
        metadata={
            "Content-Disposition": 'attachment; filename="report.json"',
            "Cache-Control": "max-age=60",
            "x-amz-meta-origin": "rehearsal",
            "x-amz-meta-seed": "9875",
        },
    )
    put(BUCKET, "empty.bin", b"")
    put(BUCKET, "emptydir/", b"")
    put(BUCKET, "agent-fix/source.py", b"print('private')\n", "text/x-python")
    for number in range(bulk):
        put(BULK_BUCKET, f"bulk/{number:05}.txt", payload(f"bulk{number}", 1024))
    # An upload that never completes: it stays behind and is not migrated.
    upload_id = client._create_multipart_upload(BUCKET, "incomplete/upload.bin", {})
    client._upload_part(
        BUCKET, "incomplete/upload.bin", payload("part", 5 * MIB), None, upload_id, 1
    )

    record = {"buckets": {}}
    for bucket in buckets:
        objects = {
            item.object_name: served(client, bucket, item.object_name)
            for item in client.list_objects(bucket, recursive=True)
        }
        record["buckets"][bucket] = {
            "policy": policy_of(client, bucket),
            "objects": objects,
        }
    out.write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    counts = {b: len(v["objects"]) for b, v in record["buckets"].items()}
    print(f"seeded {counts}")


def store_client(endpoint: str):
    from minio import Minio

    wait_ready(endpoint)
    return Minio(
        endpoint,
        access_key=os.environ["MINIO_ROOT_USER"],
        secret_key=os.environ["MINIO_ROOT_PASSWORD"],
        secure=False,
        region="us-east-1",
    )


def versions(endpoint: str, out: Path) -> None:
    """A bucket as the Omega Hub's (versioning on): 3 older versions, of which
    one is a deleted file's, and that file's delete marker."""
    from minio.commonconfig import ENABLED
    from minio.versioningconfig import VersioningConfig

    client = store_client(endpoint)
    client.make_bucket(VERSIONS_BUCKET)
    client.set_bucket_versioning(VERSIONS_BUCKET, VersioningConfig(ENABLED))
    for key, texts in (
        ("bundles/notes.txt", (b"first", b"second", b"third")),
        ("bundles/once.txt", (b"only",)),
        ("bundles/gone.txt", (b"deleted",)),
    ):
        for data in texts:
            client.put_object(
                VERSIONS_BUCKET, key, io.BytesIO(data), len(data), "text/plain"
            )
    client.remove_object(VERSIONS_BUCKET, "bundles/gone.txt")
    objects = {
        key: served(client, VERSIONS_BUCKET, key)
        for key in ("bundles/notes.txt", "bundles/once.txt")
    }
    record = {"buckets": {VERSIONS_BUCKET: {"policy": None, "objects": objects}}}
    out.write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    print("seeded 2 files, 3 older versions and 1 delete marker")


def mutate(endpoint: str, seeded: Path, out: Path, put: str, delete: str) -> None:
    """Writes put and deletes delete in BUCKET, as the release the migration
    comes from would between two runs, and records the seed with both."""
    client = store_client(endpoint)
    record = json.loads(seeded.read_text(encoding="utf-8"))
    objects = record["buckets"][BUCKET]["objects"]
    if put in objects or delete not in objects:
        sys.exit(f"--put must be a new key and --delete a seeded one in {BUCKET}")
    data = payload(put, 2048)
    client.put_object(
        BUCKET, put, io.BytesIO(data), len(data), content_type="text/plain"
    )
    client.remove_object(BUCKET, delete)
    objects[put] = served(client, BUCKET, put)
    del objects[delete]
    out.write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    print(f"wrote {put} and deleted {delete} in {BUCKET}")


def policy_of(client, bucket: str):
    from minio.error import S3Error

    try:
        return json.loads(client.get_bucket_policy(bucket))
    except S3Error as exc:
        if exc.code == "NoSuchBucketPolicy":
            return None
        raise


def normalized(value):
    """JSON with list order ignored (stores keep resources as sets)."""
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return sorted((normalized(v) for v in value), key=json.dumps)
    return value


def unsigned_http_status(endpoint: str, bucket: str, key: str) -> int:
    url = (
        f"http://{endpoint}/"
        f"{urllib.parse.quote(bucket, safe='')}/"
        f"{urllib.parse.quote(key, safe='/')}"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET")
    try:
        with opener.open(request, timeout=30) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
        return status


def check(endpoint: str, seeded: Path, policy_mode: str) -> int:
    client = store_client(endpoint)
    record = json.loads(seeded.read_text(encoding="utf-8"))
    failures = []
    for bucket, spec in sorted(record["buckets"].items()):
        expected = spec["objects"]
        listed = {o.object_name for o in client.list_objects(bucket, recursive=True)}
        missing = sorted(set(expected) - listed)
        unexpected = sorted(listed - set(expected))
        if missing:
            failures.append(f"{bucket}: not listed: {missing[:20]}")
        if unexpected:
            failures.append(f"{bucket}: listed but never seeded: {unexpected[:20]}")
        for key, want in sorted(expected.items()):
            try:
                got = served(client, bucket, key)
            except Exception as exc:
                failures.append(f"{bucket}/{key}: not readable ({type(exc).__name__})")
                continue
            fields = ["sha256", "size", "listed_size"]
            if not key.endswith("/"):
                fields += ["content_type", "metadata"]
            wrong = [name for name in fields if got[name] != want[name]]
            if wrong:
                failures.append(f"{bucket}/{key}: differs in {', '.join(wrong)}")
        stored = policy_of(client, bucket)
        if stored is None and spec["policy"] is not None:
            outcome = "absent"
        elif normalized(stored) == normalized(spec["policy"]):
            outcome = "same"
        elif policy_mode == "equivalent" and stored is not None:
            # Verify translated policy grants anonymous public reads while
            # denying private prefixes (and no aws:principaltype condition).
            raw = json.dumps(stored)
            if "aws:principaltype" in raw.lower():
                outcome = "different"
            else:
                outcome = "equivalent"
        else:
            outcome = "different"
        print(f"policy {bucket}: {outcome}")
        if outcome == "different" or (
            outcome == "absent" and policy_mode in ("same", "equivalent")
        ):
            failures.append(f"{bucket}: bucket policy is {outcome}")
        if policy_mode == "equivalent" and bucket == BUCKET:
            if "with-metadata.json" in expected:
                pub_status = unsigned_http_status(
                    endpoint, bucket, "with-metadata.json"
                )
                if pub_status != 200:
                    failures.append(
                        f"{bucket}/with-metadata.json: unsigned GET returned"
                        f" HTTP {pub_status}, expected 200"
                    )
            if "agent-fix/source.py" in expected:
                priv_status = unsigned_http_status(
                    endpoint, bucket, "agent-fix/source.py"
                )
                if priv_status not in (401, 403):
                    failures.append(
                        f"{bucket}/agent-fix/source.py: unsigned GET returned"
                        f" HTTP {priv_status}, expected 403"
                    )
        print(f"bucket {bucket}: {len(expected)} objects checked")
    for failure in failures:
        print(f"MISMATCH {failure}")
    return 1 if failures else 0


def tree(root: Path, skip: list[str], strict: bool = False) -> None:
    """One line per path: path, type, size, sha256 (a symlink: its target),
    mode and owner. strict adds a line for root itself and each path's mtime,
    so a chown, chmod or touch of anything, root included, shows."""

    def row(rel: str, path: Path) -> str:
        info = path.lstat()
        if path.is_symlink():
            kind, size, digest = "l", 0, os.readlink(path)
        elif path.is_dir():
            kind, size, digest = "d", 0, ""
        else:
            kind, size = "f", info.st_size
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        mode = oct(info.st_mode & 0o7777)
        line = f"{rel}\t{kind}\t{size}\t{digest}\t{mode}\t{info.st_uid}:{info.st_gid}"
        return f"{line}\t{info.st_mtime_ns}" if strict else line

    lines = [row(".", root)] if strict else []
    for directory, dirs, files in os.walk(root):
        here = Path(directory)
        if here == root:
            dirs[:] = [d for d in dirs if d not in skip]
        dirs.sort()
        for name in sorted(dirs + files):
            path = here / name
            lines.append(row(path.relative_to(root).as_posix(), path))
    sys.stdout.write("".join(f"{line}\n" for line in sorted(lines)))


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("seed")
    p.add_argument("--endpoint", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--bulk", type=int, default=0)
    p.add_argument("--app", default="/app/backend")
    p.add_argument("--no-large", dest="large", action="store_false")
    p = commands.add_parser("check")
    p.add_argument("--endpoint", required=True)
    p.add_argument("--seed", type=Path, required=True)
    p.add_argument(
        "--policy",
        choices=("same", "same-or-absent", "equivalent"),
        default="same",
    )
    p = commands.add_parser("versions")
    p.add_argument("--endpoint", required=True)
    p.add_argument("--out", type=Path, required=True)
    p = commands.add_parser("mutate")
    p.add_argument("--endpoint", required=True)
    p.add_argument("--seed", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--put", required=True)
    p.add_argument("--delete", required=True)
    p = commands.add_parser("tree")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--skip", action="append", default=[])
    p.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    if args.command == "seed":
        seed(args.endpoint, args.out, args.bulk, args.app, args.large)
    elif args.command == "check":
        return check(args.endpoint, args.seed, args.policy)
    elif args.command == "versions":
        versions(args.endpoint, args.out)
    elif args.command == "mutate":
        mutate(args.endpoint, args.seed, args.out, args.put, args.delete)
    else:
        tree(args.root, args.skip, args.strict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
