#!/usr/bin/env python3
"""Moves a Standalone install's objects from the MinIO store of releases up to
v1.66 into this release's VersityGW store, and swaps the two trees.

deploy/standalone/migrate-object-store drives it with the app stopped. The
image ships it as /opt/futureagi/bin/migrate_objects.py, so the copier always
matches the VersityGW it writes to. Subcommands:

  compose-facts   on the Docker host: reads `docker compose config --format
                  json` on stdin and prints the project and its app-data
                  volume. The object store's credentials go to the 0600 env
                  file named by --env-out and are never printed.
  preflight       read-only look at /data: nothing to do, a migration that is
                  done, a verified copy waiting for its swap, or a copy to make
                  (with the free space it needs: 1.05 x the objects + 1 GiB).
  prepare-target  creates /data/objects-v2 and /data/objects-v2-meta for the
                  objects user (uid 18061), as bin/start does for /data/objects.
  copy            copies the latest version of every object from the old store
                  (--src) into the new one (--dst) with its content type and
                  metadata, reads each copy back to check its size and sha256,
                  and records it in /data/objects-migration/manifest.jsonl. A
                  rerun skips what the manifest records and continues.
  swap            renames /data/objects to /data/objects.minio-legacy and the
                  new tree into its place, then writes
                  /data/objects-migration/DONE.
  restore-legacy  puts the MinIO tree back as /data/objects and keeps the new
                  tree aside as /data/objects.versity-post-migration.
  remove-legacy   deletes /data/objects.minio-legacy after a migration.

Exit codes: 0 done or nothing to do, 1 failed, 2 usage, 3 refused before
anything changed. Standard library only, except `copy`, which uses the minio
client the app depends on. Python 3.9 or newer (the host runs compose-facts).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import time
import urllib.request
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

GIB = 1 << 30
MIB = 1 << 20
# The `objects` user and group of the image (deploy/standalone/Dockerfile).
OBJECTS_UID = 18061
COPY_CHUNK = MIB
# Uploads of up to this size are one PUT; larger ones are multipart.
PART_SIZE = 64 * MIB
# S3 allows 10000 parts; larger objects get larger parts.
MAX_PARTS = 9000
NAME_MAX = 255
# The copy needs SPACE_PERCENT % of the objects' size free, plus SPACE_MARGIN.
SPACE_PERCENT = 105
SPACE_MARGIN = GIB
HEALTH_PATH = "/minio/health/live"
HEALTH_TIMEOUT = 180
# Errors listed before the copy stops; samples of keys shown per finding.
MAX_ERRORS = 20
SAMPLE = 20

DATA = "/data"
OBJECTS = "objects"
NEW = "objects-v2"
NEW_META = "objects-v2-meta"
META = "objects-meta"
LEGACY = "objects.minio-legacy"
META_PRE = "objects-meta.pre-migration"
POST = "objects.versity-post-migration"
META_POST = "objects-meta.versity-post-migration"
WORKDIR = "objects-migration"
RESTORED = "objects-migration.restored"
MANIFEST = "manifest.jsonl"
STATE = "state.json"
DONE = "DONE"
MINIO_FORMAT = ".minio.sys/format.json"
VERSITYGW = "/usr/local/bin/versitygw"

# Headers copied with each object, besides Content-Type and x-amz-meta-*.
TRANSFER_HEADERS = (
    "Cache-Control",
    "Content-Disposition",
    "Content-Encoding",
    "Content-Language",
)
SSE_HEADERS = (
    "x-amz-server-side-encryption",
    "x-amz-server-side-encryption-customer-algorithm",
)
# MinIO settings in the app's environment that make it store objects
# compressed or encrypted.
COMPRESSION_SETTINGS = ("MINIO_COMPRESSION_ENABLE", "MINIO_COMPRESS")
ENCRYPTION_PREFIXES = ("MINIO_KMS_", "MINIO_SSE_")
ENABLED = ("on", "true", "yes", "1", "enable", "enabled")

PROBLEMS = {
    "invalid_path": (
        "keys that are not a valid file path (an empty, '.' or '..' segment,"
        f" or a segment longer than {NAME_MAX} bytes)"
    ),
    "file_and_directory": "keys that are an object and the folder of others too",
    "directory_marker_with_data": "folder markers (keys ending in '/') with data",
    "encrypted": "objects stored encrypted",
    "unreadable": "objects the old store does not serve",
}


class Refusal(Exception):
    """Stops before anything changed (exit 3)."""


class MigrationError(Exception):
    """Stops with the reason (exit 1)."""


class StoreError(Exception):
    """An S3 error answer from a store, with its code."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True)
class Listed:
    key: str
    size: int
    etag: str


@dataclass(frozen=True)
class Head:
    size: int
    etag: str
    headers: dict[str, str]

    @property
    def encrypted(self) -> bool:
        return any(name in self.headers for name in SSE_HEADERS)


@dataclass
class BucketPlan:
    name: str
    sizes: dict[str, int] = field(default_factory=dict)
    etags: dict[str, str] = field(default_factory=dict)
    incomplete_uploads: int | None = None


def log(message: str) -> None:
    print(f"migrate-object-store: {message}", file=sys.stderr, flush=True)


def size_text(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            break
        value /= 1024
    if unit == "bytes":
        return f"{size} bytes"
    return f"{value:.1f} {unit} ({size} bytes)"


def sample(keys: list[str]) -> str:
    shown = ", ".join(repr(key) for key in keys[:SAMPLE])
    return shown + (f" and {len(keys) - SAMPLE} more" if len(keys) > SAMPLE else "")


# ---- the install's Compose configuration (on the Docker host) --------------


def _environment(service: dict) -> dict[str, str]:
    raw = service.get("environment") or {}
    if isinstance(raw, list):
        pairs = (item.partition("=") for item in raw if isinstance(item, str))
        raw = {name: value for name, _, value in pairs}
    return {str(k): "" if v is None else str(v) for k, v in raw.items()}


def compose_facts(config: dict) -> tuple[dict[str, str], dict[str, str]]:
    """The project and its app-data volume, and the object store's credentials,
    from `docker compose config --format json`. Refuses what is not the bundled
    store of a Standalone install on a default local volume."""
    app = (config.get("services") or {}).get("app")
    if not isinstance(app, dict):
        raise Refusal(
            "this Compose project has no `app` service, so it is not a Standalone"
            " install. Distributed installs keep their own MinIO and need no"
            " migration."
        )
    env = _environment(app)
    backend = env.get("STORAGE_BACKEND", "").strip().lower()
    bundled = env.get("STORAGE_BUNDLED", "").strip().lower() == "true"
    if backend != "minio" or not bundled:
        raise Refusal(
            "the app does not use the bundled object store"
            f" (STORAGE_BACKEND={backend or 'unset'}): there is nothing to migrate."
        )
    compressed = [n for n in COMPRESSION_SETTINGS if env.get(n, "").lower() in ENABLED]
    encrypted = sorted(
        name
        for name, value in env.items()
        if name.startswith(ENCRYPTION_PREFIXES) and value.strip()
    )
    if compressed or encrypted:
        raise Refusal(
            "the bundled store is set to keep objects compressed or encrypted"
            f" ({', '.join(compressed + encrypted)}); this migration moves plain"
            " objects only."
        )
    mounts = [
        mount
        for mount in app.get("volumes") or []
        if isinstance(mount, dict) and mount.get("target") == DATA
    ]
    if (
        len(mounts) != 1
        or mounts[0].get("type") != "volume"
        or mounts[0].get("source") != "app-data"
    ):
        raise Refusal(
            "the app service does not keep /data on the app-data volume; this"
            " migration supports the volume docker-compose.yml declares."
        )
    declared = (config.get("volumes") or {}).get("app-data") or {}
    if (
        declared.get("external")
        or declared.get("driver") not in (None, "", "local")
        or declared.get("driver_opts")
    ):
        raise Refusal(
            "the app-data volume is external or has its own driver settings; this"
            " migration supports the default local volume only."
        )
    project = str(config.get("name") or "")
    if not project:
        raise Refusal("docker compose config names no project.")
    volume = str(declared.get("name") or f"{project}_app-data")
    user = env.get("MINIO_ROOT_USER") or env.get("S3_ACCESS_KEY") or "futureagi"
    password = (
        env.get("MINIO_ROOT_PASSWORD") or env.get("S3_SECRET_KEY") or "futureagi"
    )
    if any(c in value for value in (user, password) for c in "\r\n\0"):
        raise Refusal(
            "the object store's credentials contain a line break, which a"
            " container env file cannot carry."
        )
    facts = {"project": project, "volume": volume, "image": str(app.get("image"))}
    credentials = {
        "MINIO_ROOT_USER": user,
        "MINIO_ROOT_PASSWORD": password,
        "ROOT_ACCESS_KEY_ID": user,
        "ROOT_SECRET_ACCESS_KEY": password,
    }
    return facts, credentials


def write_env_file(path: Path, values: dict[str, str]) -> None:
    """A docker --env-file only the caller can read; it must not exist yet."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.writelines(f"{name}={value}\n" for name, value in values.items())


# ---- /data: state, space, renames ------------------------------------------


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    fsync_dir(path.parent)


def read_state(data: Path) -> dict:
    path = data / WORKDIR / STATE
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise MigrationError(f"{path} is not readable JSON: {exc}") from None


def write_state(data: Path, state: dict) -> None:
    work = data / WORKDIR
    work.mkdir(mode=0o700, exist_ok=True)
    atomic_write(work / STATE, json.dumps(state, indent=2, sort_keys=True) + "\n")


def tree_bytes(root: Path) -> int:
    """The apparent size of every file under root, as `du -sb` counts it."""
    total = 0
    for directory, _, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except FileNotFoundError:
                pass
    return total


def disk_free(path: Path) -> int:
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def required_free_bytes(used: int, already_copied: int = 0) -> int:
    """Free space the copy needs: 1.05 x the objects plus 1 GiB, less what an
    earlier run has copied already."""
    with_overhead = -(-used * SPACE_PERCENT // 100)  # rounded up
    return max(0, with_overhead + SPACE_MARGIN - already_copied)


def preflight(data: Path, versitygw: str = VERSITYGW) -> dict[str, str]:
    """What /data needs. Reads only."""
    # A restore that did not finish comes first: the DONE marker of the
    # migration it undoes may still be there.
    phase = read_state(data).get("phase")
    if phase == "restoring":
        raise Refusal(
            "putting the MinIO tree back did not finish: run"
            " migrate-object-store --restore-legacy again."
        )
    if (data / WORKDIR / DONE).exists():
        return {"status": "done"}
    if phase in ("copied", "swapping"):
        return {"status": "swap"}
    objects = data / OBJECTS
    if not (objects / MINIO_FORMAT).is_file():
        marker = objects / MINIO_FORMAT.split("/", 1)[0]
        if marker.exists() or marker.is_symlink():
            # The object store stays off for this tree (bin/objects-store), so
            # "nothing to migrate" would leave it off with no next step.
            raise Refusal(
                f"/data/{OBJECTS}/{marker.name} is there without"
                f" {MINIO_FORMAT.split('/', 1)[1]}, so this is not a MinIO tree"
                " this tool can copy, and the object store stays off for it."
                " Nothing was changed."
            )
        return {"status": "nothing"}
    if not os.access(versitygw, os.X_OK):
        raise Refusal(
            f"this image has no {versitygw}: pass the futureagi/standalone image"
            " of the release you are upgrading to as --to-image."
        )
    used = tree_bytes(objects)
    copied = tree_bytes(data / NEW) if (data / NEW).is_dir() else 0
    needed = required_free_bytes(used, copied)
    free = disk_free(data)
    if free < needed:
        less = f", less {size_text(copied)} copied already" if copied else ""
        raise Refusal(
            f"not enough free space on the volume: {size_text(free)} free,"
            f" {size_text(needed)} needed (1.05 x {size_text(used)} of objects"
            f" + 1 GiB{less}). Nothing was changed."
        )
    info = objects.stat()
    return {
        "status": "copy",
        "owner": f"{info.st_uid}:{info.st_gid}",
        "used": str(used),
        "free": str(free),
        "needed": str(needed),
    }


def prepare_target(
    data: Path,
    source: str,
    target: str,
    uid: int = OBJECTS_UID,
    gid: int = OBJECTS_UID,
) -> None:
    """The new tree and its metadata directory, owned by the objects user, and
    /data traversable by its group (root:objects 0710, as bin/start sets it)."""
    for name in (NEW, NEW_META):
        path = data / name
        path.mkdir(mode=0o700, exist_ok=True)
        os.chown(path, uid, gid)
        os.chmod(path, 0o700)
    info = data.stat()
    if info.st_gid != gid:
        os.chown(data, -1, gid)
    os.chmod(data, (info.st_mode & 0o7777) | 0o010)
    state = read_state(data)
    if state.get("phase") not in ("copied", "swapping", "done"):
        state.update(phase="stopped", source=source, target=target)
        write_state(data, state)


def free_name(data: Path, base: str) -> str:
    name, number = base, 1
    while os.path.lexists(data / name):
        number += 1
        name = f"{base}.{number}"
    return name


def run_renames(
    data: Path, steps: tuple[tuple[str, str, bool], ...], state: dict, key: str
) -> None:
    """Renames (source, target, optional) in order, recording each in the state
    file. A rerun after a stop continues: a step whose source is gone and whose
    target exists was done before the stop."""
    for index, (source, target, optional) in enumerate(steps):
        if index < int(state.get(key, 0)):
            continue
        src, dst = data / source, data / target
        have_src, have_dst = os.path.lexists(src), os.path.lexists(dst)
        if have_src and have_dst:
            raise MigrationError(
                f"cannot rename {src} to {dst}: both exist. Nothing was deleted;"
                " move one of them aside and run this again."
            )
        if have_src:
            os.rename(src, dst)
            fsync_dir(data)
        elif not have_dst and not optional:
            raise MigrationError(f"cannot rename {src} to {dst}: {src} is missing.")
        state[key] = index + 1
        write_state(data, state)


SWAP_STEPS = (
    (OBJECTS, LEGACY, False),
    (NEW, OBJECTS, False),
    (META, META_PRE, True),
    (NEW_META, META, False),
)


def swap(data: Path) -> None:
    """Puts the verified copy in place of the MinIO tree."""
    if (data / WORKDIR / DONE).exists():
        log("the migration is done already.")
        return
    state = read_state(data)
    if state.get("phase") not in ("copied", "swapping"):
        raise Refusal(
            f"there is no verified copy to swap in (phase {state.get('phase')!r});"
            " run the migration."
        )
    state["phase"] = "swapping"
    write_state(data, state)
    run_renames(data, SWAP_STEPS, state, "swap_steps")
    state["phase"] = "done"
    write_state(data, state)
    done = {
        name: state[name]
        for name in ("buckets", "incomplete_uploads", "policies", "source", "target")
        if name in state
    }
    atomic_write(data / WORKDIR / DONE, json.dumps(done, indent=2, sort_keys=True))
    log(
        f"/data/{OBJECTS} holds the migrated objects. MinIO's tree is kept as"
        f" /data/{LEGACY} ({size_text(tree_bytes(data / LEGACY))})."
    )


def restore_legacy(data: Path) -> None:
    """Puts the MinIO tree back as /data/objects. The migrated tree, with any
    object uploaded since, is kept aside, never deleted."""
    state = read_state(data)
    if state.get("phase") != "restoring":
        if not (data / WORKDIR / DONE).exists():
            raise Refusal(
                "there is no finished migration to undo (no"
                f" /data/{WORKDIR}/{DONE})."
            )
        if not os.path.lexists(data / LEGACY):
            raise Refusal(
                f"/data/{LEGACY} is gone (removed with --remove-legacy): restore"
                " the app-data volume from a backup instead."
            )
        state.update(
            phase="restoring",
            aside=free_name(data, POST),
            meta_aside=free_name(data, META_POST),
        )
        write_state(data, state)
    steps = (
        (OBJECTS, state["aside"], False),
        (LEGACY, OBJECTS, False),
        (META, state["meta_aside"], True),
        (META_PRE, META, True),
    )
    run_renames(data, steps, state, "restore_steps")
    # A later migration starts again from an empty work directory.
    kept = free_name(data, RESTORED)
    os.rename(data / WORKDIR, data / kept)
    fsync_dir(data)
    log(
        f"/data/{OBJECTS} is MinIO's tree again. The migrated tree is kept as"
        f" /data/{state['aside']}, and the migration's records as /data/{kept}."
    )


def remove_legacy(data: Path) -> None:
    if read_state(data).get("phase") != "done" or not (data / WORKDIR / DONE).exists():
        raise Refusal(
            f"there is no finished migration (no /data/{WORKDIR}/{DONE}); nothing"
            " was removed."
        )
    legacy = data / LEGACY
    if not os.path.lexists(legacy):
        log(f"/data/{LEGACY} is removed already.")
        return
    size = tree_bytes(legacy)
    shutil.rmtree(legacy)
    log(f"removed /data/{LEGACY} ({size_text(size)}).")


# ---- the copy ---------------------------------------------------------------


def posix_problems(listed: Iterable[tuple[str, int]]) -> dict[str, list[str]]:
    """Keys a directory tree cannot hold as they are, by reason."""
    items = list(listed)
    files = {key for key, _ in items if not key.endswith("/")}
    problems: dict[str, list[str]] = {}
    for key, size in items:
        path = key[:-1] if key.endswith("/") else key
        segments = path.split("/")
        if any(s in ("", ".", "..") for s in segments) or any(
            len(s.encode("utf-8")) > NAME_MAX for s in segments
        ):
            problems.setdefault("invalid_path", []).append(key)
            continue
        if key.endswith("/") and size > 0:
            problems.setdefault("directory_marker_with_data", []).append(key)
        parents = ["/".join(segments[:i]) for i in range(1, len(segments))]
        if key.endswith("/"):
            parents.append(path)
        for parent in parents:
            if parent in files:
                pair = f"{parent} and {key}"
                problems.setdefault("file_and_directory", []).append(pair)
                break
    return problems


def transfer_headers(headers: dict[str, str]) -> tuple[str, dict[str, str]]:
    """The Content-Type and the metadata a copy carries over: the
    TRANSFER_HEADERS that are set and every x-amz-meta-* header."""
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    content_type = lowered.get("content-type") or "application/octet-stream"
    metadata = {
        name: lowered[name.lower()]
        for name in TRANSFER_HEADERS
        if lowered.get(name.lower())
    }
    metadata.update(
        (name, value)
        for name, value in sorted(lowered.items())
        if name.startswith("x-amz-meta-")
    )
    return content_type, metadata


def part_size_for(size: int) -> int:
    """64 MiB parts, larger ones when that would make more than MAX_PARTS."""
    return max(PART_SIZE, math.ceil(size / MAX_PARTS / MIB) * MIB)


class HashingReader:
    """Reads a stream, keeping its sha256 and length."""

    def __init__(self, stream):
        self._stream = stream
        self._hash = hashlib.sha256()
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size if size and size > 0 else None)
        self._hash.update(data)
        self.count += len(data)
        return data

    def hexdigest(self) -> str:
        return self._hash.hexdigest()


def stream_sha256(stream) -> tuple[str, int]:
    reader = HashingReader(stream)
    try:
        while reader.read(COPY_CHUNK):
            pass
    finally:
        stream.close()
    return reader.hexdigest(), reader.count


def scan(src, latest_only: bool) -> list[BucketPlan]:
    """Every bucket and object of the old store. Refuses, before anything is
    copied, what this migration cannot move as it is."""
    plans: list[BucketPlan] = []
    findings: list[str] = []
    for bucket in sorted(src.buckets()):
        plan = BucketPlan(bucket)
        status = src.versioning(bucket)
        if status in ("Enabled", "Suspended") and not latest_only:
            findings.append(
                f"bucket {bucket}: versioning is {status}, so it can hold older"
                " versions and delete markers. Run with --latest-only to copy"
                " the current version of each object."
            )
        if src.default_encryption(bucket):
            findings.append(f"bucket {bucket}: default encryption is set.")
        listed = list(src.list_objects(bucket))
        for item in listed:
            plan.sizes[item.key] = item.size
            plan.etags[item.key] = item.etag
        problems = posix_problems((item.key, item.size) for item in listed)
        invalid = set(problems.get("invalid_path", ()))
        for item in listed:
            if item.key in invalid:
                continue
            try:
                head = src.head(bucket, item.key)
            except StoreError as exc:
                entry = f"{item.key} ({exc.code})"
                problems.setdefault("unreadable", []).append(entry)
                continue
            if head.encrypted:
                problems.setdefault("encrypted", []).append(item.key)
        for reason in PROBLEMS:
            keys = problems.get(reason)
            if keys:
                findings.append(
                    f"bucket {bucket}: {len(keys)} {PROBLEMS[reason]}: {sample(keys)}"
                )
        plan.incomplete_uploads = src.incomplete_uploads(bucket)
        plans.append(plan)
    if findings:
        raise Refusal(
            "the old store holds objects this migration cannot move as they are;"
            " nothing was copied:\n  " + "\n  ".join(findings)
        )
    return plans


class Manifest:
    """/data/objects-migration/manifest.jsonl: one verified copy per line."""

    def __init__(self, path: Path):
        self.path = path
        self.rows: dict[tuple[str, str], dict] = {}

    def load(self) -> None:
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            return
        lines = content.split(b"\n")
        tail = lines.pop()
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                self.rows[(row["bucket"], row["key"])] = row
            except (ValueError, KeyError, TypeError):
                raise MigrationError(
                    f"{self.path} line {number} is not a copy record. Move the file"
                    " aside to check every object again."
                ) from None
        if tail:
            # The copy stopped while writing this line: its object is copied
            # again.
            with open(self.path, "r+b") as handle:
                handle.truncate(len(content) - len(tail))
            log(f"dropped the unfinished last line of {self.path}.")

    def add(self, row: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.rows[(row["bucket"], row["key"])] = row

    def drop(self, keys: list[tuple[str, str]]) -> None:
        """Rewrites the file without these records."""
        for key in keys:
            self.rows.pop(key, None)
        partial = self.path.with_name(self.path.name + ".partial")
        with open(partial, "w", encoding="utf-8") as handle:
            for row in self.rows.values():
                handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, self.path)


def copy_policy(src, dst, bucket: str) -> str:
    """Copies the bucket's access policy when the new store accepts it. One it
    refuses is left out: the app writes its own policy for the bucket."""
    policy = src.policy(bucket)
    if policy is None:
        return "none"
    try:
        dst.set_policy(bucket, policy)
    except StoreError as exc:
        log(
            f"bucket {bucket}: its access policy was not copied, the new store does"
            f" not accept it ({exc.code}). The app sets the bucket's policy itself"
            " when it next uses the bucket."
        )
        return "not copied"
    return "copied"


def copy_object(src, dst, bucket: str, key: str) -> dict:
    """Copies one object and reads it back; the manifest row on success."""
    head = src.head(bucket, key)
    content_type, metadata = transfer_headers(head.headers)
    stream = src.open(bucket, key)
    reader = HashingReader(stream)
    try:
        dst.put(bucket, key, reader, head.size, content_type, metadata)
    finally:
        stream.close()
    if reader.count != head.size:
        raise MigrationError(
            f"read {reader.count} bytes, the old store lists {head.size}"
        )
    copied = dst.head(bucket, key)
    if copied.size != head.size:
        raise MigrationError(
            f"the new store holds {copied.size} bytes, the old one {head.size}"
        )
    # A folder marker is a directory on the new store, without headers.
    if not key.endswith("/") and transfer_headers(copied.headers) != (
        content_type,
        metadata,
    ):
        raise MigrationError("the new store does not return the same metadata")
    sha256, count = stream_sha256(dst.open(bucket, key))
    if count != head.size or sha256 != reader.hexdigest():
        raise MigrationError("its sha256 read back from the new store differs")
    return {
        "bucket": bucket,
        "key": key,
        "sha256": sha256,
        "size": head.size,
        "src_etag": head.etag,
    }


def verify(plans: list[BucketPlan], dst, manifest: Manifest) -> list[str]:
    """Per bucket, the new store and the manifest hold exactly the old store's
    keys, at the old store's sizes."""
    errors = []
    extra_buckets = sorted(set(dst.buckets()) - {plan.name for plan in plans})
    if extra_buckets:
        errors.append(
            f"the new store has buckets the old one does not: {sample(extra_buckets)}"
        )
    for plan in plans:
        source = set(plan.sizes)
        target = {item.key for item in dst.list_objects(plan.name)}
        rows = {k: r for (b, k), r in manifest.rows.items() if b == plan.name}
        checks = (
            ("missing from the new store", source - target),
            ("in the new store but not in the old one", target - source),
            ("without a verified copy in the manifest", source - set(rows)),
            ("in the manifest but not in the old store", set(rows) - source),
            (
                "recorded at another size",
                {k for k in source & set(rows) if rows[k]["size"] != plan.sizes[k]},
            ),
        )
        for what, keys in checks:
            if keys:
                errors.append(
                    f"bucket {plan.name}: {len(keys)} objects {what}:"
                    f" {sample(sorted(keys))}"
                )
    return errors


def prune_removed(plans: list[BucketPlan], dst, manifest: Manifest) -> None:
    """Takes out of the new store, and out of the manifest, what an earlier run
    copied that the old store no longer holds: objects or buckets deleted since
    (the old release may run between two migration runs). Writes only to the
    new store."""
    wanted = {plan.name: set(plan.sizes) for plan in plans}
    removed = 0
    for bucket in dst.buckets():
        keys = wanted.get(bucket)
        for item in list(dst.list_objects(bucket)):
            if keys is None or item.key not in keys:
                dst.remove(bucket, item.key)
                removed += 1
        if keys is None:
            dst.remove_bucket(bucket)
            log(f"bucket {bucket}: no longer in the old store, removed from the copy.")
    stale = [
        (bucket, key)
        for bucket, key in manifest.rows
        if key not in wanted.get(bucket, ())
    ]
    if stale:
        manifest.drop(stale)
    if removed or stale:
        log(
            f"{removed} copied objects and {len(stale)} copy records the old store"
            " no longer holds were removed."
        )


def run_copy(src, dst, data: Path, latest_only: bool = False) -> dict:
    """Copies, verifies and records every object; the bucket counts."""
    plans = scan(src, latest_only)
    work = data / WORKDIR
    work.mkdir(mode=0o700, exist_ok=True)
    manifest = Manifest(work / MANIFEST)
    manifest.load()
    prune_removed(plans, dst, manifest)
    state = read_state(data)
    state.pop("errors", None)
    state["phase"] = "copying"
    write_state(data, state)
    errors: list[str] = []
    policies: dict[str, str] = {}
    for plan in plans:
        if len(errors) >= MAX_ERRORS:
            break
        if not dst.bucket_exists(plan.name):
            dst.make_bucket(plan.name)
        policies[plan.name] = copy_policy(src, dst, plan.name)
        copied = skipped = 0
        for key in sorted(plan.sizes):
            row = manifest.rows.get((plan.name, key))
            if (
                row
                and row["size"] == plan.sizes[key]
                and row["src_etag"] == plan.etags[key]
                and dst.size_of(plan.name, key) == row["size"]
            ):
                skipped += 1
                continue
            try:
                verified = copy_object(src, dst, plan.name, key)
            except (MigrationError, StoreError) as exc:
                errors.append(f"{plan.name}/{key}: {exc}")
            except Exception as exc:  # a dropped connection, a short read
                errors.append(f"{plan.name}/{key}: {type(exc).__name__}: {exc}")
            else:
                manifest.add(verified)
                copied += 1
                if copied % 500 == 0:
                    log(f"bucket {plan.name}: {copied} objects copied so far")
                continue
            if len(errors) >= MAX_ERRORS:
                break
        uploads = plan.incomplete_uploads
        log(
            f"bucket {plan.name}: {len(plan.sizes)} objects ({copied} copied now,"
            f" {skipped} by an earlier run); access policy: {policies[plan.name]};"
            f" unfinished multipart uploads left out:"
            f" {'unknown' if uploads is None else uploads}"
        )
    if not errors:
        errors = verify(plans, dst, manifest)
    if errors:
        state.update(phase="copy-failed", errors=errors[:MAX_ERRORS])
        write_state(data, state)
        raise MigrationError(
            f"the copy is not complete; /data/{OBJECTS} is unchanged. Run the"
            " migration again to continue:\n  " + "\n  ".join(errors[:MAX_ERRORS])
        )
    counts = {plan.name: len(plan.sizes) for plan in plans}
    state.update(
        phase="copied",
        buckets=counts,
        policies=policies,
        incomplete_uploads={p.name: p.incomplete_uploads for p in plans},
    )
    write_state(data, state)
    log(f"every object is copied and verified: {sum(counts.values())} objects.")
    return counts


# ---- the stores (S3 API through the minio client) --------------------------


class _Body:
    def __init__(self, response):
        self._response = response

    def read(self, size: int | None = None) -> bytes:
        return self._response.read(size)

    def close(self) -> None:
        self._response.close()
        self._response.release_conn()


class MinioStore:
    """One store, through the minio client the app uses."""

    def __init__(self, endpoint: str, access_key: str, secret_key: str):
        # Imported here: the other subcommands and the unit tests run without it.
        from minio import Minio
        from minio.error import S3Error

        self._error = S3Error
        self._client = Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=False,
            region="us-east-1",
        )

    def _call(self, method, *args, **kwargs):
        try:
            return method(*args, **kwargs)
        except self._error as exc:
            raise StoreError(exc.code or "S3Error", exc.message or "") from None

    def buckets(self) -> list[str]:
        return [b.name for b in self._call(self._client.list_buckets)]

    def bucket_exists(self, bucket: str) -> bool:
        return self._call(self._client.bucket_exists, bucket)

    def make_bucket(self, bucket: str) -> None:
        self._call(self._client.make_bucket, bucket)

    def remove(self, bucket: str, key: str) -> None:
        self._call(self._client.remove_object, bucket, key)

    def remove_bucket(self, bucket: str) -> None:
        self._call(self._client.remove_bucket, bucket)

    def versioning(self, bucket: str) -> str:
        return self._call(self._client.get_bucket_versioning, bucket).status or ""

    def default_encryption(self, bucket: str) -> bool:
        return self._call(self._client.get_bucket_encryption, bucket) is not None

    def policy(self, bucket: str) -> str | None:
        try:
            return self._call(self._client.get_bucket_policy, bucket)
        except StoreError as exc:
            if exc.code == "NoSuchBucketPolicy":
                return None
            raise

    def set_policy(self, bucket: str, policy: str) -> None:
        self._call(self._client.set_bucket_policy, bucket, policy)

    def list_objects(self, bucket: str) -> Iterator[Listed]:
        objects = self._client.list_objects(bucket, recursive=True)
        try:
            for item in objects:
                yield Listed(item.object_name, item.size or 0, item.etag or "")
        except self._error as exc:
            raise StoreError(exc.code or "S3Error", exc.message or "") from None

    def head(self, bucket: str, key: str) -> Head:
        stat = self._call(self._client.stat_object, bucket, key)
        headers = {str(k).lower(): str(v) for k, v in (stat.metadata or {}).items()}
        return Head(stat.size or 0, stat.etag or "", headers)

    def size_of(self, bucket: str, key: str) -> int | None:
        try:
            return self.head(bucket, key).size
        except StoreError:
            return None

    def open(self, bucket: str, key: str) -> _Body:
        return _Body(self._call(self._client.get_object, bucket, key))

    def put(self, bucket, key, reader, size, content_type, metadata) -> None:
        self._call(
            self._client.put_object,
            bucket,
            key,
            reader,
            size,
            content_type=content_type,
            metadata=metadata,
            part_size=part_size_for(size),
            num_parallel_uploads=1,
        )

    def incomplete_uploads(self, bucket: str) -> int | None:
        """Unfinished multipart uploads (left out of the copy), or None when
        the store does not list them."""
        count, key_marker, upload_marker = 0, None, None
        try:
            while True:
                result = self._client._list_multipart_uploads(
                    bucket, key_marker=key_marker, upload_id_marker=upload_marker
                )
                count += len(result.uploads)
                if not result.is_truncated or not result.uploads:
                    return count
                key_marker = result.uploads[-1].object_name
                upload_marker = result.uploads[-1].upload_id
        except Exception as exc:  # informational only
            log(f"bucket {bucket}: unfinished multipart uploads not listed ({exc})")
            return None


def wait_ready(endpoint: str, timeout: int = HEALTH_TIMEOUT) -> None:
    url = f"http://{endpoint}{HEALTH_PATH}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while True:
        try:
            with opener.open(url, timeout=5) as response:
                if response.status == 200:
                    return
        except OSError:  # refused, reset, timed out or an HTTP error answer
            pass
        if time.monotonic() > deadline:
            raise MigrationError(f"{endpoint} did not answer {HEALTH_PATH} in time")
        time.sleep(1)


def credentials(user_var: str, password_var: str) -> tuple[str, str]:
    user, password = os.environ.get(user_var), os.environ.get(password_var)
    if not user or not password:
        raise MigrationError(f"{user_var} and {password_var} must be set")
    return user, password


# ---- command line -----------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="migrate_objects.py",
        description="Moves the bundled object store's data from MinIO to VersityGW.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    facts = commands.add_parser("compose-facts")
    facts.add_argument("--env-out", type=Path, required=True)
    sub = {}
    for name in (
        "preflight",
        "prepare-target",
        "copy",
        "swap",
        "restore-legacy",
        "remove-legacy",
    ):
        sub[name] = commands.add_parser(name)
        sub[name].add_argument("--data", type=Path, default=Path(DATA))
    sub["prepare-target"].add_argument("--from", dest="source", default="")
    sub["prepare-target"].add_argument("--to", dest="target", default="")
    sub["copy"].add_argument("--src", required=True, help="old store, host:port")
    sub["copy"].add_argument("--dst", required=True, help="new store, host:port")
    sub["copy"].add_argument("--latest-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "compose-facts":
            found, secrets = compose_facts(json.load(sys.stdin))
            write_env_file(args.env_out, secrets)
            for name, value in found.items():
                print(f"{name}={value}")
        elif args.command == "preflight":
            for name, value in preflight(args.data).items():
                print(f"{name}={value}")
        elif args.command == "prepare-target":
            prepare_target(args.data, args.source, args.target)
        elif args.command == "copy":
            wait_ready(args.src)
            wait_ready(args.dst)
            src = MinioStore(
                args.src, *credentials("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD")
            )
            dst = MinioStore(
                args.dst,
                *credentials("ROOT_ACCESS_KEY_ID", "ROOT_SECRET_ACCESS_KEY"),
            )
            run_copy(src, dst, args.data, latest_only=args.latest_only)
        elif args.command == "swap":
            swap(args.data)
        elif args.command == "restore-legacy":
            restore_legacy(args.data)
        elif args.command == "remove-legacy":
            remove_legacy(args.data)
    except Refusal as exc:
        log(str(exc))
        return 3
    except (MigrationError, StoreError) as exc:
        log(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
