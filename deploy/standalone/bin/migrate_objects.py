#!/usr/bin/env python3
"""Moves a Standalone install's objects from the MinIO store that earlier
releases bundled into this release's VersityGW store, and swaps the two trees.

deploy/standalone/migrate-object-store drives it with the app stopped. The
image ships it as /opt/futureagi/bin/migrate_objects.py, so the copier always
matches the VersityGW it writes to. Subcommands:

  compose-facts   on the Docker host: reads `docker compose config --format
                  json` on stdin and prints the project and its app-data
                  volume. The keys the MinIO store was created with come from
                  --old-keys: the app's credential lines of the releases with
                  that store, resolved by docker compose on the install's
                  .env (see the script). They go to the 0600 env file named
                  by --env-out and are never printed.
  lock            takes /data/objects-migration/lock for one run of
                  migrate-object-store (--run, with the Docker host's name and
                  the script's PID): created with O_EXCL, so a second run is
                  refused while the first holds it. --replace RUN takes over
                  the lock of a run the script found gone (see the script).
  unlock          releases the lock this run holds (--run), or any lock
                  (--force, for migrate-object-store --break-lock).
  preflight       read-only look at /data: nothing to do, a migration that is
                  done, a swap that stopped part way, or a copy to make (with
                  the free space it needs, see required_free_bytes).
  scan            lists every bucket and object of the old store (--src) and
                  refuses what this migration cannot move, before anything is
                  written; records the listing as
                  /data/objects-migration/plan.json for this run.
  prepare-target  creates /data/objects-v2 and /data/objects-v2-meta for the
                  objects user (uid 18061), as bin/start does for /data/objects.
  copy            copies the latest version of every object the plan lists
                  from the old store (--src) into the new one (--dst) with its
                  content type and metadata, reads each copy back to check its
                  size and sha256, and records it in
                  /data/objects-migration/manifest.jsonl. A record counts only
                  while the old store lists its object at the same size, ETag
                  and modification time; anything else is copied again. Then
                  it lists the old store again and stops if anything changed,
                  and records a fingerprint of MinIO's files.
  swap            checks MinIO's files against that fingerprint, then renames
                  /data/objects to /data/objects.minio-legacy and the new tree
                  into its place, and writes /data/objects-migration/DONE.
  restore-legacy  puts the MinIO tree back as /data/objects and keeps the new
                  tree aside as /data/objects.versity-post-migration; after a
                  swap that stopped part way, undoes its renames instead.
  remove-legacy   deletes /data/objects.minio-legacy after a migration.

Every subcommand that writes to /data except lock and unlock needs the --run
that holds the lock.

Exit codes: 0 done or nothing to do, 1 failed, 2 usage, 3 refused before this
subcommand changed anything under /data. Standard library only, except `scan`
and `copy`, which use the minio client the app depends on. Python 3.9 or newer
(the host runs compose-facts).
"""

from __future__ import annotations

import argparse
import errno
import fnmatch
import hashlib
import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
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
# The copy needs SPACE_PERCENT % of what the objects take on disk free, plus
# SIDECAR_ALLOWANCE per file of the old tree for the new store's metadata
# files (objects-v2-meta, a few small files per object), plus SPACE_MARGIN.
SPACE_PERCENT = 105
SIDECAR_ALLOWANCE = 16 * 1024
SPACE_MARGIN = GIB
# Free space left aside while copying and checked again before the swap: the
# renames, the state files and the app's first start need it.
SWAP_FREE = 512 * MIB
# Write errors that mean the volume is full.
OUT_OF_SPACE = (errno.ENOSPC, errno.EDQUOT)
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
# The older object versions of the store that serves /data/objects (its
# --versioning-dir). They belong to the migrated tree: a restore moves them
# aside with it, so a later migration never finds another tree's versions.
VERSIONS = "objects-versions"
VERSIONS_POST = "objects-versions.versity-post-migration"
WORKDIR = "objects-migration"
RESTORED = "objects-migration.restored"
MANIFEST = "manifest.jsonl"
STATE = "state.json"
PLAN = "plan.json"
LOCK = "lock"
DONE = "DONE"
# Subcommands that take --run; all but lock refuse unless that run holds it.
LOCKED = (
    "lock",
    "scan",
    "prepare-target",
    "copy",
    "swap",
    "restore-legacy",
    "remove-legacy",
)
MINIO_FORMAT = ".minio.sys/format.json"
VERSITYGW = "/usr/local/bin/versitygw"
ANONYMOUS_READ_ACTION = "s3:GetObject"
PRIVATE_OBJECTS_SID = "PrivateObjectsNotAnonymous"
# Kept identical to futureagi/tfc/utils/storage_client.py PRIVATE_PREFIXES
# (enforced by deploy/tests/test_standalone_object_migration.py).
PRIVATE_PREFIXES = (
    "agent-fix/",
    "harness-sources/",
    "code-archives/",
    "harness-conversations/",
    "falcon-ai/",
    "agent-contracts/",
    "harness-environments/",
    "harness-suites/",
    "harness-authoring/",
    "harness-sealed/",
    "harness-assembled/",
    "harness-bundles/",
    "harness-bundle-uploads/",
    "harness-releases/",
    "harness-customizations/",
    "harness-diagnostics/",
    "harness-build-checkpoints/",
    "environment-source-imports/",
    "environment-source-snapshots/",
    "harness-design-documents/",
    "harness-trial-media/",
    "knowledge-base/",
    "rl-logs/",
    "environment-contracts/",
    "compare/",
)
POLICY_REJECT_CODES = ("MalformedPolicy", "InvalidPolicyDocument")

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
    """Stops before this subcommand changed anything under /data (exit 3)."""


class LockHeld(Refusal):
    """Another run holds the lock; holder is what its lock file says."""

    def __init__(self, message: str, holder: dict):
        super().__init__(message)
        self.holder = holder


class MigrationError(Exception):
    """Stops with the reason (exit 1)."""


class OutOfSpace(MigrationError):
    """The volume has too little free space left to go on copying."""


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
    # When the store last wrote the object, as its listing gives it ("" when
    # the listing gives none).
    modified: str = ""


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
    modified: dict[str, str] = field(default_factory=dict)
    incomplete_uploads: int | None = None

    def add(self, item: Listed) -> None:
        self.sizes[item.key] = item.size
        self.etags[item.key] = item.etag
        self.modified[item.key] = item.modified

    def version(self, key: str) -> tuple[int, str, str]:
        """What the listing says of the object: size, ETag, modified."""
        return self.sizes[key], self.etags[key], self.modified.get(key, "")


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


def old_store_keys(old_keys: dict) -> tuple[str, str]:
    """The keys the MinIO store was created with: MINIO_ROOT_USER and
    MINIO_ROOT_PASSWORD of the `keys` service in old_keys, the `docker compose
    config --format json` of a file that holds only the app's credential lines
    of the releases with that store, `${MINIO_ROOT_USER:-futureagi}` and
    `${MINIO_ROOT_PASSWORD:-futureagi}`, resolved on the install's .env as
    those releases resolved them. Never the app container's environment: the
    new store's start may put keys of its own there."""
    service = (old_keys.get("services") or {}).get("keys")
    env = _environment(service) if isinstance(service, dict) else {}
    user = env.get("MINIO_ROOT_USER") or "futureagi"
    password = env.get("MINIO_ROOT_PASSWORD") or "futureagi"
    return user, password


def compose_facts(
    config: dict, old_keys: dict
) -> tuple[dict[str, str], dict[str, str]]:
    """The project and its app-data volume from `docker compose config --format
    json`, and the keys the MinIO store was created with (old_store_keys).
    Refuses what is not the bundled store of a Standalone install on a default
    local volume."""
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
    user, password = old_store_keys(old_keys)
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


def disk_usage(root: Path) -> tuple[int, int]:
    """What the files under root take on disk, and how many there are. A file
    counts its allocated blocks (st_blocks x 512), or its apparent size where
    that is larger or the file system reports no blocks."""
    total = files = 0
    for directory, _, names in os.walk(root):
        for name in names:
            try:
                info = os.lstat(os.path.join(directory, name))
            except FileNotFoundError:
                continue
            total += max(getattr(info, "st_blocks", 0) * 512, info.st_size)
            files += 1
    return total, files


def disk_free(path: Path) -> int:
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def required_free_bytes(used: int, already_copied: int = 0, files: int = 0) -> int:
    """Free space the copy needs: 1.05 x what the objects take on disk, plus
    SIDECAR_ALLOWANCE per file for the new store's metadata, plus 1 GiB, less
    what an earlier run has copied already."""
    with_overhead = -(-used * SPACE_PERCENT // 100)  # rounded up
    allowance = files * SIDECAR_ALLOWANCE
    return max(0, with_overhead + allowance + SPACE_MARGIN - already_copied)


def refuse_links(data: Path, names: Iterable[str] = (NEW, NEW_META, WORKDIR)) -> None:
    """The migration writes only into directories it made: refuses a symbolic
    link, or anything but a directory, in the place of one."""
    for name in names:
        path = data / name
        if path.is_symlink():
            raise Refusal(
                f"/data/{name} is a symbolic link; the migration writes only into"
                " a directory of its own there. Move it aside and run this again."
            )
        if os.path.lexists(path) and not path.is_dir():
            raise Refusal(
                f"/data/{name} is there and is not a directory. Move it aside and"
                " run this again."
            )


def swap_started(data: Path, state: dict) -> bool:
    """A swap has renamed something: a step is recorded, or MinIO's tree is
    renamed already (the stop came before the state file had the step)."""
    if int(state.get("swap_steps", 0)) >= 1:
        return True
    return (
        os.path.lexists(data / LEGACY) and not (data / OBJECTS / MINIO_FORMAT).is_file()
    )


def source_fingerprint(data: Path) -> str:
    """MinIO's files under /data/objects outside .minio.sys, as a count and one
    sha256 over every path, with each file's size and modification time: an
    object MinIO writes, deletes or expires changes it, while MinIO's own
    records under .minio.sys do not."""
    root = data / OBJECTS
    rows = []
    for directory, dirs, files in os.walk(root):
        if directory == str(root):
            dirs[:] = [name for name in dirs if name != ".minio.sys"]
        for name in dirs:
            rows.append(f"d\0{os.path.relpath(os.path.join(directory, name), root)}")
        for name in files:
            path = os.path.join(directory, name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            relative = os.path.relpath(path, root)
            rows.append(f"f\0{relative}\0{info.st_size}\0{info.st_mtime_ns}")
    digest = hashlib.sha256()
    for row in sorted(rows):
        digest.update(row.encode("utf-8", "surrogateescape") + b"\n")
    return f"{len(rows)}:{digest.hexdigest()}"


# ---- the lock: one run at a time ---------------------------------------------


def read_lock(data: Path) -> dict | None:
    """The lock file's holder, None without a lock file, {} for a lock file
    that is not readable (a run stopped while it wrote it)."""
    try:
        holder = json.loads((data / WORKDIR / LOCK).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return holder if isinstance(holder, dict) else {}


def describe_holder(holder: dict) -> str:
    fields = [f"run {holder.get('run') or 'unknown'}"]
    if holder.get("pid") or holder.get("host"):
        fields.append(f"pid {holder.get('pid', '?')} on host {holder.get('host', '?')}")
    if holder.get("started"):
        fields.append(f"since {holder['started']}")
    return ", ".join(fields)


def take_lock(data: Path, run: str, host: str, pid: int, replace: str = "") -> None:
    """Creates /data/objects-migration/lock for this run (O_EXCL, so only one
    run can). With replace, first sets aside the lock of that run, which the
    caller found gone. Raises LockHeld while another run holds it."""
    refuse_links(data, (WORKDIR,))
    work = data / WORKDIR
    work.mkdir(mode=0o700, exist_ok=True)
    path = work / LOCK
    if replace:
        holder = read_lock(data)
        if holder is None or holder.get("run") != replace:
            raise Refusal(
                f"the lock is not run {replace}'s any more"
                f" ({describe_holder(holder or {})}); nothing was replaced."
            )
        stale = work / f"{LOCK}.stale"
        os.replace(path, stale)
        try:
            moved = json.loads(stale.read_text(encoding="utf-8"))
        except ValueError:
            moved = {}
        if not isinstance(moved, dict) or moved.get("run") != replace:
            # Another run took it over in between: its lock goes back.
            os.rename(stale, path)
            raise Refusal(f"run {replace}'s lock was taken over by another run.")
        os.unlink(stale)
        log(f"took over the lock of {describe_holder(holder)}, which is gone.")
    holder = {
        "run": run,
        "host": host,
        "pid": pid,
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        current = read_lock(data) or {}
        raise LockHeld(
            f"another migrate-object-store run holds /data/{WORKDIR}/{LOCK}"
            f" ({describe_holder(current)}).",
            current,
        ) from None
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(holder, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    fsync_dir(work)


def check_lock(data: Path, run: str) -> None:
    """Refuses unless this run holds the lock."""
    holder = read_lock(data)
    if holder is None or holder.get("run") != run:
        held = "nobody" if holder is None else describe_holder(holder)
        raise Refusal(
            f"this run ({run}) does not hold /data/{WORKDIR}/{LOCK} (held by"
            f" {held}); nothing was changed."
        )


def release_lock(data: Path, run: str = "", force: bool = False) -> None:
    """Removes the lock if this run holds it (any lock with force), and the
    work directory if nothing else is in it."""
    holder = read_lock(data)
    if holder is None:
        return
    if not force and holder.get("run") != run:
        log(f"the lock is held by {describe_holder(holder)}; it stays in place.")
        return
    (data / WORKDIR / LOCK).unlink()
    fsync_dir(data / WORKDIR)
    if force:
        log(f"removed the lock of {describe_holder(holder)}.")
    try:
        (data / WORKDIR).rmdir()
    except OSError:  # not empty: the migration's records stay
        pass


def preflight(data: Path, versitygw: str = VERSITYGW) -> dict[str, str]:
    """What /data needs. Reads only."""
    # A restore that did not finish comes first: the DONE marker of the
    # migration it undoes may still be there.
    state = read_state(data)
    phase = state.get("phase")
    if phase in ("restoring", "undoing-swap"):
        raise Refusal(
            "putting the MinIO tree back did not finish: run"
            " migrate-object-store --restore-legacy again."
        )
    if (data / WORKDIR / DONE).exists():
        return {"status": "done"}
    # Only a swap that renamed something already goes on from where it
    # stopped (including a prior crash after phase="done" before DONE was
    # written). A copy that is complete but not swapped in is checked against
    # the old store again, and copied again where that changed, first.
    if phase in ("swapping", "done") and swap_started(data, state):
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
    refuse_links(data)
    if not os.access(versitygw, os.X_OK):
        raise Refusal(
            f"this image has no {versitygw}: pass the futureagi/standalone image"
            " of the release you are upgrading to as --to-image."
        )
    used, files = disk_usage(objects)
    copied = sum(disk_usage(data / name)[0] for name in (NEW, NEW_META))
    needed = required_free_bytes(used, copied, files)
    free = disk_free(data)
    if free < needed:
        less = f", less {size_text(copied)} copied already" if copied else ""
        raise Refusal(
            f"not enough free space on the volume: {size_text(free)} free,"
            f" {size_text(needed)} needed (1.05 x {size_text(used)} the objects"
            f" take on disk + {size_text(files * SIDECAR_ALLOWANCE)} for the new"
            f" store's metadata of {files} files + 1 GiB{less}). Nothing was"
            " changed."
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
    /data traversable by its group (root:objects 0710, as bin/start sets it).
    Refuses a symbolic link or a file in the place of either, before any
    change."""
    refuse_links(data, (NEW, NEW_META))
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


def swap(data: Path, run: str = "") -> None:
    """Puts the verified copy in place of the MinIO tree. Before the first
    rename: the copy must be this run's (when run is given), MinIO's files must
    be as they were when the copy was last checked against the old store
    (source_fingerprint), the new trees must be directories of their own,
    every name the renames make must be free, and the volume must have
    SWAP_FREE left."""
    if (data / WORKDIR / DONE).exists():
        log("the migration is done already.")
        return
    state = read_state(data)
    if state.get("phase") not in ("copied", "swapping") and not (
        state.get("phase") == "done" and swap_started(data, state)
    ):
        raise Refusal(
            f"there is no verified copy to swap in (phase {state.get('phase')!r});"
            " run the migration."
        )
    if not swap_started(data, state):
        if run and state.get("copied_run") != run:
            raise Refusal(
                "the copy was checked by an earlier run, not this one: run the"
                " migration, which checks the old store again before the swap."
                " Nothing was renamed."
            )
        refuse_links(data, (NEW, NEW_META))
        recorded = state.get("source_tree")
        if not recorded or source_fingerprint(data) != recorded:
            raise Refusal(
                f"MinIO's files under /data/{OBJECTS} changed after the copy was"
                " last checked against the old store, so the copy is not swapped"
                " in. Nothing was renamed. Keep the app stopped and run the"
                " migration again: it checks every object of the old store again"
                " and copies what changed."
            )
        for source, target in ((OBJECTS, LEGACY), (META, META_PRE)):
            if os.path.lexists(data / source) and os.path.lexists(data / target):
                raise MigrationError(
                    f"cannot rename /data/{source} to /data/{target}: both exist."
                    " Nothing was renamed or deleted; move"
                    f" /data/{target} aside and run the migration again."
                )
        free = disk_free(data)
        if free < SWAP_FREE:
            raise MigrationError(
                f"not enough free space to put the copy in place: {size_text(free)}"
                f" free, {size_text(SWAP_FREE)} needed. Nothing was renamed:"
                f" /data/{OBJECTS} is unchanged. Make room on the volume and run"
                " the migration again."
            )
    state["phase"] = "swapping"
    write_state(data, state)
    run_renames(data, SWAP_STEPS, state, "swap_steps")
    done = {
        name: state[name]
        for name in ("buckets", "incomplete_uploads", "policies", "source", "target")
        if name in state
    }
    atomic_write(data / WORKDIR / DONE, json.dumps(done, indent=2, sort_keys=True))
    state["phase"] = "done"
    write_state(data, state)
    log(
        f"/data/{OBJECTS} holds the migrated objects. MinIO's tree is kept as"
        f" /data/{LEGACY} ({size_text(tree_bytes(data / LEGACY))})."
    )


def undo_swap(data: Path, state: dict) -> None:
    """Undoes the renames of a swap that stopped part way, the last one first:
    MinIO's tree goes back to /data/objects and the copy to /data/objects-v2.
    A step the state file records is done; the step after it may be done too
    (the stop came before the state file had it), which its names tell."""
    done = int(state.get("swap_steps", 0))
    state["phase"] = "undoing-swap"
    write_state(data, state)
    for index in reversed(range(min(done + 1, len(SWAP_STEPS)))):
        source, target, _ = SWAP_STEPS[index]
        have_src = os.path.lexists(data / source)
        have_dst = os.path.lexists(data / target)
        if have_dst and not have_src:
            os.rename(data / target, data / source)
            fsync_dir(data)
            state["swap_steps"] = index
            write_state(data, state)
        elif have_dst and have_src and index < done:
            raise MigrationError(
                f"cannot rename /data/{target} back to /data/{source}: both"
                " exist. Nothing was deleted; move one of them aside and run"
                " --restore-legacy again."
            )
    for name in ("swap_steps", "copied_run", "source_tree"):
        state.pop(name, None)
    state["phase"] = "stopped"
    write_state(data, state)
    log(
        f"the swap that stopped part way is undone: /data/{OBJECTS} is MinIO's"
        f" tree again and the copy is back as /data/{NEW}. A later migration"
        " checks every object of the old store again."
    )


def restore_legacy(data: Path) -> None:
    """Puts the MinIO tree back as /data/objects. The migrated tree, with any
    object uploaded since, is kept aside, never deleted. A swap that stopped
    part way is undone instead (undo_swap)."""
    state = read_state(data)
    if state.get("phase") == "undoing-swap" or (
        state.get("phase") == "swapping"
        and not (data / WORKDIR / DONE).exists()
        and swap_started(data, state)
    ):
        undo_swap(data, state)
        return
    if state.get("phase") != "restoring":
        if not (data / WORKDIR / DONE).exists():
            raise Refusal(
                f"there is no finished migration to undo (no /data/{WORKDIR}/{DONE})."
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
            versions_aside=free_name(data, VERSIONS_POST),
        )
        write_state(data, state)
    if "versions_aside" not in state:
        # A restore that an earlier release of this script started.
        state["versions_aside"] = free_name(data, VERSIONS_POST)
        write_state(data, state)
    steps = (
        (OBJECTS, state["aside"], False),
        (LEGACY, OBJECTS, False),
        (META, state["meta_aside"], True),
        (META_PRE, META, True),
        (VERSIONS, state["versions_aside"], True),
    )
    run_renames(data, steps, state, "restore_steps")
    # A later migration starts again from an empty work directory.
    kept = free_name(data, RESTORED)
    os.rename(data / WORKDIR, data / kept)
    fsync_dir(data)
    if os.path.lexists(data / kept / LOCK):
        # The lock of this run stays where the run releases it.
        (data / WORKDIR).mkdir(mode=0o700)
        os.rename(data / kept / LOCK, data / WORKDIR / LOCK)
        fsync_dir(data / WORKDIR)
    log(
        f"/data/{OBJECTS} is MinIO's tree again. The migrated tree is kept as"
        f" /data/{state['aside']}, and the migration's records as /data/{kept}."
    )


def remove_legacy(data: Path) -> None:
    phase = read_state(data).get("phase")
    if not (data / WORKDIR / DONE).exists() or phase in ("restoring", "undoing-swap"):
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


def scan(src, latest_only: bool, *, retry_command: str = "") -> list[BucketPlan]:
    """Every bucket and object of the old store. Refuses, before anything is
    copied, what this migration cannot move as it is."""
    plans: list[BucketPlan] = []
    findings: list[str] = []
    for bucket in sorted(src.buckets()):
        plan = BucketPlan(bucket)
        status = src.versioning(bucket)
        if status in ("Enabled", "Suspended") and not latest_only:
            older_versions, delete_markers, affected_keys = src.version_history(bucket)
            if older_versions == 0 and delete_markers == 0:
                log(
                    f"bucket {bucket}: versioning is {status}, but it holds no"
                    " older versions or delete markers; proceeding."
                )
            else:
                parts = []
                if older_versions:
                    noun = "older version" if older_versions == 1 else "older versions"
                    parts.append(f"{older_versions} {noun}")
                if delete_markers:
                    noun = "delete marker" if delete_markers == 1 else "delete markers"
                    parts.append(f"{delete_markers} {noun}")
                dropped = " and ".join(parts)
                keys_note = f" ({sample(affected_keys)})" if affected_keys else ""
                cmd_hint = (
                    f"Run `{retry_command}`"
                    if retry_command
                    else "Run with --latest-only"
                )
                findings.append(
                    f"bucket {bucket}: versioning is {status} and holds {dropped}"
                    f" that --latest-only would drop{keys_note}. {cmd_hint} to"
                    " copy only the current version of each object."
                )
        if src.default_encryption(bucket):
            findings.append(f"bucket {bucket}: default encryption is set.")
        raw_policy = src.policy(bucket)
        if raw_policy and "aws:principaltype" in raw_policy.lower():
            try:
                equivalent_versity_policy(
                    bucket, raw_policy, reject_code="MalformedPolicy"
                )
            except Refusal as exc:
                findings.append(str(exc))
        listed = list(src.list_objects(bucket))
        for item in listed:
            plan.add(item)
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


def write_plan(data: Path, plans: list[BucketPlan], run: str) -> None:
    """The scan's listing, for this run's copy: /data/objects-migration/plan.json."""
    work = data / WORKDIR
    work.mkdir(mode=0o700, exist_ok=True)
    record = {
        "run": run,
        "buckets": [
            {
                "name": plan.name,
                "incomplete_uploads": plan.incomplete_uploads,
                "objects": [[key, *plan.version(key)] for key in sorted(plan.sizes)],
            }
            for plan in plans
        ],
    }
    atomic_write(work / PLAN, json.dumps(record, sort_keys=True) + "\n")


def read_plan(data: Path, run: str) -> list[BucketPlan]:
    """The listing this run's scan recorded."""
    path = data / WORKDIR / PLAN
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("run") != run:
            raise MigrationError(
                f"{path} is from another run ({record.get('run')}): run the"
                " migration again; it lists the old store first."
            )
        plans = []
        for bucket in record["buckets"]:
            plan = BucketPlan(bucket["name"])
            plan.incomplete_uploads = bucket.get("incomplete_uploads")
            for key, size, etag, modified in bucket["objects"]:
                plan.add(Listed(key, size, etag, modified))
            plans.append(plan)
    except FileNotFoundError:
        raise MigrationError(
            f"{path} is missing: run the migration again; it lists the old store first."
        ) from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise MigrationError(f"{path} is not a listing this tool wrote.") from None
    return plans


def scan_to_plan(
    src,
    data: Path,
    run: str,
    latest_only: bool = False,
    *,
    retry_command: str = "",
) -> None:
    """scan, then the plan for this run's copy. A refusal writes nothing."""
    plans = scan(src, latest_only, retry_command=retry_command)
    write_plan(data, plans, run)
    count = sum(len(plan.sizes) for plan in plans)
    log(f"the old store holds {count} objects in {len(plans)} buckets.")


def changes_since(plans: list[BucketPlan], src) -> list[str]:
    """What the old store lists now that differs from the plan: buckets and
    objects added, removed or written since (size, ETag or modified)."""
    errors = []
    planned = {plan.name: plan for plan in plans}
    buckets = set(src.buckets())
    for what, names in (
        ("added", buckets - set(planned)),
        ("removed", set(planned) - buckets),
    ):
        if names:
            errors.append(f"buckets {what}: {sample(sorted(names))}")
    for plan in plans:
        if plan.name not in buckets:
            continue
        now = {item.key: item for item in src.list_objects(plan.name)}
        keys = set(plan.sizes)
        written = {
            key
            for key in keys & set(now)
            if (now[key].size, now[key].etag, now[key].modified) != plan.version(key)
        }
        for what, changed in (
            ("added", set(now) - keys),
            ("removed", keys - set(now)),
            ("written", written),
        ):
            if changed:
                errors.append(
                    f"bucket {plan.name}: {len(changed)} objects {what}:"
                    f" {sample(sorted(changed))}"
                )
    return errors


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


def _as_str_list(value: object) -> list[str] | None:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def _is_anonymous_principal(principal: object) -> bool:
    if principal == "*":
        return True
    if isinstance(principal, dict) and set(principal) == {"AWS"}:
        aws = principal["AWS"]
        return aws == "*" or aws == ["*"]
    return False


def _grants_object_read(actions: list[str]) -> bool:
    return any(
        action.lower() in ("s3:getobject", "s3:get*", "s3:*", "*") for action in actions
    )


def _is_minio_anonymous_condition(condition: object) -> bool:
    if condition is None or condition == {}:
        return True
    if not isinstance(condition, dict) or len(condition) != 1:
        return False
    operator, clause = next(iter(condition.items()))
    if not isinstance(operator, str) or operator.lower() != "stringequals":
        return False
    if not isinstance(clause, dict) or len(clause) != 1:
        return False
    key, value = next(iter(clause.items()))
    if not isinstance(key, str) or key.lower() != "aws:principaltype":
        return False
    values = _as_str_list(value)
    return bool(values) and all(item.lower() == "anonymous" for item in values)


def versity_bucket_policy(
    bucket: str, extra_denied_resources: Iterable[str] = ()
) -> dict:
    """The application's current VersityGW policy for a public-read bucket,
    with every PRIVATE_PREFIXES entry (plus any extra denied resources) kept
    inaccessible to unsigned callers."""
    denied = {f"arn:aws:s3:::{bucket}/{prefix}*" for prefix in PRIVATE_PREFIXES}
    denied.update(extra_denied_resources)
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": ["*"]},
                "Action": [ANONYMOUS_READ_ACTION],
                "Resource": [f"arn:aws:s3:::{bucket}/*"],
            },
            {
                "Sid": PRIVATE_OBJECTS_SID,
                "Effect": "Deny",
                "Principal": {"AWS": ["*"]},
                "Action": [ANONYMOUS_READ_ACTION],
                "Resource": sorted(denied),
            },
        ],
    }


def equivalent_versity_policy(
    bucket: str, raw_policy: str, *, reject_code: str = ""
) -> str:
    """Translate a MinIO bucket policy that VersityGW refused into the
    application's equivalent VersityGW policy, without ever making a bucket or
    prefix public that was not public before. Raises Refusal if the old policy
    cannot be expressed safely."""
    why = f" ({reject_code})" if reject_code else ""
    prefix = f"bucket {bucket}: its access policy was refused by the new store{why}"
    try:
        parsed = json.loads(raw_policy)
    except (TypeError, ValueError) as exc:
        raise Refusal(
            f"{prefix} and could not be parsed as JSON ({exc}); refusing to"
            " replace it with a broader policy."
        ) from None
    if not isinstance(parsed, dict):
        raise Refusal(
            f"{prefix} and is not a JSON policy object; refusing to replace it."
        )
    statements = parsed.get("Statement")
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list) or not statements:
        raise Refusal(f"{prefix} and has no policy statements; refusing to replace it.")

    whole_bucket_arn = f"arn:aws:s3:::{bucket}/*"
    bucket_prefix_arn = f"arn:aws:s3:::{bucket}/"
    allows_whole_bucket_read = False
    denies_whole_bucket_read = False
    narrow_allow_resources: list[str] = []
    old_denied_resources: set[str] = set()

    for statement in statements:
        if not isinstance(statement, dict):
            raise Refusal(
                f"{prefix} and contains a non-object statement; refusing to replace it."
            )
        for unsupported in ("NotPrincipal", "NotAction", "NotResource"):
            if unsupported in statement:
                raise Refusal(
                    f"{prefix} and uses {unsupported}, whose public scope"
                    " cannot be verified without risking wider access."
                )
        effect = statement.get("Effect")
        if effect not in ("Allow", "Deny"):
            raise Refusal(
                f"{prefix} and uses unsupported Effect {effect!r}; refusing to"
                " replace it."
            )
        if not _is_anonymous_principal(statement.get("Principal")):
            raise Refusal(
                f"{prefix} and grants or denies access to a named principal,"
                " which cannot be expressed with the application's anonymous"
                " read policy."
            )
        actions = _as_str_list(statement.get("Action"))
        resources = _as_str_list(statement.get("Resource"))
        if not actions or not resources:
            raise Refusal(
                f"{prefix} and has a statement without string Action/Resource"
                " values; refusing to replace it."
            )
        condition = statement.get("Condition")
        if effect == "Allow":
            if condition:
                raise Refusal(
                    f"{prefix} and puts a Condition on an Allow statement,"
                    " which cannot be dropped without widening public access."
                )
            if _grants_object_read(actions):
                if (
                    whole_bucket_arn in resources
                    or "arn:aws:s3:::*" in resources
                    or "*" in resources
                ):
                    allows_whole_bucket_read = True
                else:
                    narrow_allow_resources.extend(resources)
        else:
            if not _is_minio_anonymous_condition(condition):
                raise Refusal(
                    f"{prefix} and puts an unsupported Condition on a Deny"
                    " statement; refusing to drop it."
                )
            if _grants_object_read(actions):
                for resource in resources:
                    if resource in (whole_bucket_arn, "arn:aws:s3:::*", "*"):
                        denies_whole_bucket_read = True
                    elif resource.startswith(bucket_prefix_arn) and len(resource) > len(
                        bucket_prefix_arn
                    ):
                        old_denied_resources.add(resource)
                    else:
                        raise Refusal(
                            f"{prefix} and denies unsupported resource"
                            f" {resource!r}, which cannot be expressed safely."
                        )

    if denies_whole_bucket_read or not allows_whole_bucket_read:
        if narrow_allow_resources and not denies_whole_bucket_read:
            raise Refusal(
                f"{prefix} and only allows anonymous reads on specific"
                f" resources ({sample(sorted(set(narrow_allow_resources)))}),"
                " which cannot be expressed with the application's whole-bucket"
                " public read policy without making other prefixes public."
            )
        raise Refusal(
            f"{prefix} and does not allow anonymous object reads on the whole"
            " bucket, so the migration refuses to replace it with the"
            " application's public read policy."
        )

    return json.dumps(
        versity_bucket_policy(bucket, extra_denied_resources=old_denied_resources)
    )


def copy_policy(src, dst, bucket: str) -> str:
    """Copies the bucket's access policy when the new store accepts it. When
    VersityGW refuses an older MinIO policy (e.g. aws:principaltype condition),
    writes the application's equivalent VersityGW policy after verifying the
    old policy's public scope so no private bucket or prefix becomes public."""
    policy = src.policy(bucket)
    if policy is None:
        return "none"
    try:
        dst.set_policy(bucket, policy)
    except StoreError as exc:
        if exc.code not in POLICY_REJECT_CODES:
            raise
        translated = equivalent_versity_policy(bucket, policy, reject_code=exc.code)
        try:
            dst.set_policy(bucket, translated)
        except StoreError as exc2:
            raise Refusal(
                f"bucket {bucket}: the new store refused both the old access"
                f" policy ({exc.code}) and the application's equivalent"
                f" VersityGW policy ({exc2.code})."
            ) from None
        log(
            f"bucket {bucket}: the new store refused the old access policy"
            f" ({exc.code}); wrote the application's equivalent VersityGW"
            " policy instead."
        )
        return "translated"
    return "copied"


def _policy_anonymous_access_rules(
    bucket: str, raw_policy: str | None
) -> tuple[bool, list[str]]:
    """Return (allows_whole_bucket_read, denied_key_patterns) for an effective
    bucket policy JSON string."""
    if not raw_policy:
        return False, []
    try:
        parsed = json.loads(raw_policy)
    except (TypeError, ValueError):
        return False, []
    statements = parsed.get("Statement") if isinstance(parsed, dict) else None
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list):
        return False, []
    whole_bucket_arn = f"arn:aws:s3:::{bucket}/*"
    bucket_prefix_arn = f"arn:aws:s3:::{bucket}/"
    allows_whole = False
    denied_patterns: list[str] = []
    for statement in statements:
        if not isinstance(statement, dict):
            continue
        if not _is_anonymous_principal(statement.get("Principal")):
            continue
        actions = _as_str_list(statement.get("Action")) or []
        resources = _as_str_list(statement.get("Resource")) or []
        if not _grants_object_read(actions):
            continue
        effect = statement.get("Effect")
        if effect == "Allow" and not statement.get("Condition"):
            if (
                whole_bucket_arn in resources
                or "arn:aws:s3:::*" in resources
                or "*" in resources
            ):
                allows_whole = True
        elif effect == "Deny":
            for resource in resources:
                if resource in (whole_bucket_arn, "arn:aws:s3:::*", "*"):
                    return False, ["*"]
                if resource.startswith(bucket_prefix_arn):
                    denied_patterns.append(resource[len(bucket_prefix_arn) :])
    return allows_whole, denied_patterns


def verify_bucket_access(dst, bucket: str, plan: BucketPlan) -> list[str]:
    """Verify via unsigned HTTP reads on dst (when supported) that a sample
    previously public object is readable (HTTP 200) and a sample private object
    is not (HTTP 401/403)."""
    unsigned_status = getattr(dst, "unsigned_status", None)
    if not callable(unsigned_status):
        return []
    keys = [key for key in sorted(plan.sizes) if not key.endswith("/")]
    if not keys:
        return []
    allows_whole, denied_patterns = _policy_anonymous_access_rules(
        bucket, dst.policy(bucket)
    )
    errors: list[str] = []
    if not allows_whole:
        sample_key = keys[0]
        status = unsigned_status(bucket, sample_key)
        if status not in (401, 403):
            errors.append(
                f"bucket {bucket}: sample private object {sample_key!r} returned"
                f" HTTP {status} without credentials (expected 403)"
            )
        return errors

    sample_public = None
    sample_private = None
    for key in keys:
        is_private = any(fnmatch.fnmatchcase(key, pat) for pat in denied_patterns)
        if is_private and sample_private is None:
            sample_private = key
        elif not is_private and sample_public is None:
            sample_public = key
        if sample_public is not None and sample_private is not None:
            break
    if sample_public is not None:
        status = unsigned_status(bucket, sample_public)
        if status != 200:
            errors.append(
                f"bucket {bucket}: sample public object {sample_public!r}"
                f" returned HTTP {status} without credentials (expected 200)"
            )
    if sample_private is not None:
        status = unsigned_status(bucket, sample_private)
        if status not in (401, 403):
            errors.append(
                f"bucket {bucket}: sample private object {sample_private!r}"
                f" returned HTTP {status} without credentials (expected 403)"
            )
    return errors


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


def row_matches(row: dict, plan: BucketPlan, key: str) -> bool:
    """The manifest row records the version of the object the plan lists."""
    recorded = (row.get("size"), row.get("src_etag"), row.get("src_modified", ""))
    return recorded == plan.version(key)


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
                "recorded at another size, ETag or modification time",
                {k for k in source & set(rows) if not row_matches(rows[k], plan, k)},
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
    copied that the old store does not hold now: objects or buckets deleted
    since (when the release you came from ran again between two runs of the
    migration). Writes only to the new store."""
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
            log(f"bucket {bucket}: not in the old store now, removed from the copy.")
    stale = [
        (bucket, key)
        for bucket, key in manifest.rows
        if key not in wanted.get(bucket, ())
    ]
    if stale:
        manifest.drop(stale)
    if removed or stale:
        log(
            f"{removed} copied objects and {len(stale)} copy records of objects"
            " the old store does not hold now were removed."
        )


def space_for(size: int) -> int:
    """Free space to have before copying an object of this size: the object,
    its metadata files and SWAP_FREE, which stays free for the swap."""
    return size + SIDECAR_ALLOWANCE + SWAP_FREE


def out_of_space(data: Path, size: int, copied: int) -> OutOfSpace:
    free = disk_free(data)
    return OutOfSpace(
        "the volume has too little free space to go on with the copy:"
        f" {size_text(free)} free, {size_text(space_for(size))} needed for the next"
        f" object and the swap, after {copied} objects copied in this run."
        f" /data/{OBJECTS} is unchanged and nothing was swapped in. Make room on"
        " the volume (or move it to a larger disk) and run the migration again:"
        " it continues where it stopped."
    )


def record_stop(data: Path, state: dict, errors: list[str]) -> None:
    """phase copy-failed with the errors; a full disk may refuse even that, and
    the next run then finds phase copying, which it treats the same."""
    state.update(phase="copy-failed", errors=errors[:MAX_ERRORS])
    try:
        write_state(data, state)
    except OSError as exc:
        log(f"could not record the stop in /data/{WORKDIR}/{STATE} ({exc}).")


def copy_bucket(src, dst, data, plan, manifest, errors) -> tuple[int, int]:
    """Copies what the manifest does not record for the version the plan
    lists; (copied, skipped). Stops at once when the volume is full."""
    copied = skipped = 0
    for key in sorted(plan.sizes):
        row = manifest.rows.get((plan.name, key))
        if (
            row
            and row_matches(row, plan, key)
            and dst.size_of(plan.name, key) == row["size"]
        ):
            skipped += 1
            continue
        size = plan.sizes[key]
        if disk_free(data) < space_for(size):
            raise out_of_space(data, size, copied)
        try:
            verified = copy_object(src, dst, plan.name, key)
            # The record names the version the listing gave, which the next
            # run's listing is compared with.
            verified["src_etag"] = plan.etags[key]
            verified["src_modified"] = plan.modified.get(key, "")
            manifest.add(verified)
        except OSError as exc:
            if exc.errno in OUT_OF_SPACE:
                raise out_of_space(data, size, copied) from None
            errors.append(f"{plan.name}/{key}: {type(exc).__name__}: {exc}")
        except (MigrationError, StoreError) as exc:
            # The new store answers a full disk with an S3 error of its own.
            if disk_free(data) < space_for(size):
                raise out_of_space(data, size, copied) from None
            errors.append(f"{plan.name}/{key}: {exc}")
        except Exception as exc:  # a dropped connection, a short read
            if disk_free(data) < space_for(size):
                raise out_of_space(data, size, copied) from None
            errors.append(f"{plan.name}/{key}: {type(exc).__name__}: {exc}")
        else:
            copied += 1
            if copied % 500 == 0:
                log(f"bucket {plan.name}: {copied} objects copied so far")
            continue
        if len(errors) >= MAX_ERRORS:
            break
    return copied, skipped


def run_copy(
    src,
    dst,
    data: Path,
    latest_only: bool = False,
    plans: list[BucketPlan] | None = None,
    run: str = "",
) -> dict:
    """Copies, verifies and records every object of the plan (by default, a
    scan made now), then lists the old store again and stops if anything
    changed since the plan; the bucket counts."""
    state = read_state(data)
    if state.get("phase") == "swapping" and swap_started(data, state):
        raise Refusal("a swap is under way: run the migration to finish it.")
    if plans is None:
        plans = scan(src, latest_only)
    work = data / WORKDIR
    work.mkdir(mode=0o700, exist_ok=True)
    manifest = Manifest(work / MANIFEST)
    manifest.load()
    prune_removed(plans, dst, manifest)
    for name in ("errors", "copied_run", "swap_steps", "source_tree"):
        state.pop(name, None)
    state["phase"] = "copying"
    write_state(data, state)
    errors: list[str] = []
    policies: dict[str, str] = {}
    try:
        for plan in plans:
            if len(errors) >= MAX_ERRORS:
                break
            if not dst.bucket_exists(plan.name):
                dst.make_bucket(plan.name)
            policies[plan.name] = copy_policy(src, dst, plan.name)
            copied, skipped = copy_bucket(src, dst, data, plan, manifest, errors)
            uploads = plan.incomplete_uploads
            log(
                f"bucket {plan.name}: {len(plan.sizes)} objects ({copied} copied"
                f" now, {skipped} by an earlier run); access policy:"
                f" {policies[plan.name]}; unfinished multipart uploads left out:"
                f" {'unknown' if uploads is None else uploads}"
            )
    except OutOfSpace as exc:
        record_stop(data, state, [str(exc)])
        raise
    if not errors:
        errors = verify(plans, dst, manifest)
    if not errors:
        for plan in plans:
            errors.extend(verify_bucket_access(dst, plan.name, plan))
    if errors:
        record_stop(data, state, errors)
        raise MigrationError(
            f"the copy is not complete; /data/{OBJECTS} is unchanged. Run the"
            " migration again to continue:\n  " + "\n  ".join(errors[:MAX_ERRORS])
        )
    # The app stays stopped from the scan through the swap: anything the old
    # store lists differently now was written by something else, or by MinIO
    # acting on a lifecycle rule, and the copy is not swapped in. The
    # fingerprint is taken first, so the swap catches any change after it.
    tree = source_fingerprint(data)
    changed = changes_since(plans, src)
    if changed:
        record_stop(data, state, changed)
        raise MigrationError(
            "the old store changed while it was copied, so the copy is not"
            f" swapped in; /data/{OBJECTS} is unchanged. Check that nothing else"
            " uses the volume (the app container stays stopped until the"
            " migration is done; MinIO also deletes objects that a lifecycle"
            " rule expires), then run the migration again: it copies what"
            " changed.\n  " + "\n  ".join(changed[:MAX_ERRORS])
        )
    counts = {plan.name: len(plan.sizes) for plan in plans}
    state.update(
        phase="copied",
        copied_run=run,
        source_tree=tree,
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

        self._endpoint = endpoint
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

    def version_history(self, bucket: str) -> tuple[int, int, list[str]]:
        """Count non-current older versions and delete markers in a versioned
        bucket, plus a deduplicated list of affected object keys."""
        older_versions = 0
        delete_markers = 0
        affected: list[str] = []
        seen: set[str] = set()
        objects = self._client.list_objects(
            bucket, recursive=True, include_version=True
        )
        try:
            for item in objects:
                if getattr(item, "is_delete_marker", False):
                    delete_markers += 1
                    if item.object_name not in seen:
                        seen.add(item.object_name)
                        affected.append(item.object_name)
                # The client hands on the listing's text, "true" or "false".
                # Anything but a clear "true" counts as an older version: one
                # that is missed here is deleted with MinIO's tree later on.
                elif str(item.is_latest).strip().lower() != "true":
                    older_versions += 1
                    if item.object_name not in seen:
                        seen.add(item.object_name)
                        affected.append(item.object_name)
        except self._error as exc:
            raise StoreError(exc.code or "S3Error", exc.message or "") from None
        return older_versions, delete_markers, sorted(affected)

    def unsigned_status(self, bucket: str, key: str) -> int:
        """HTTP status code for an unsigned GET request against this store."""
        url = (
            f"http://{self._endpoint}/"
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
        except OSError as exc:
            raise MigrationError(
                f"cannot check unsigned read of {bucket}/{key}: {exc}"
            ) from None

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
                modified = item.last_modified
                yield Listed(
                    item.object_name,
                    item.size or 0,
                    item.etag or "",
                    modified.isoformat() if modified else "",
                )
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
    facts.add_argument("--old-keys", type=Path, required=True)
    sub = {}
    for name in (
        "lock",
        "unlock",
        "preflight",
        "scan",
        "prepare-target",
        "copy",
        "swap",
        "restore-legacy",
        "remove-legacy",
    ):
        sub[name] = commands.add_parser(name)
        sub[name].add_argument("--data", type=Path, default=Path(DATA))
    # Every subcommand that writes needs the run that holds the lock.
    # `scan --check-only` reads only (before the app stops) and needs no --run.
    for name in LOCKED:
        sub[name].add_argument("--run", required=(name != "scan"))
    sub["lock"].add_argument("--host", required=True)
    sub["lock"].add_argument("--pid", type=int, required=True)
    sub["lock"].add_argument("--replace", default="", metavar="RUN")
    release = sub["unlock"].add_mutually_exclusive_group(required=True)
    release.add_argument("--run")
    release.add_argument("--force", action="store_true")
    sub["prepare-target"].add_argument("--from", dest="source", default="")
    sub["prepare-target"].add_argument("--to", dest="target", default="")
    for name in ("scan", "copy"):
        sub[name].add_argument("--src", required=True, help="old store, host:port")
    sub["scan"].add_argument("--latest-only", action="store_true")
    sub["scan"].add_argument("--check-only", action="store_true")
    sub["scan"].add_argument("--retry-command", default="")
    sub["scan"].add_argument("--health-timeout", type=int, default=HEALTH_TIMEOUT)
    sub["copy"].add_argument("--dst", required=True, help="new store, host:port")
    args = parser.parse_args(argv)
    if args.command == "scan" and not args.check_only and not args.run:
        parser.error("scan requires --run unless --check-only is set")
    try:
        if args.command in LOCKED and args.command != "lock":
            if not (args.command == "scan" and args.check_only):
                check_lock(args.data, args.run)
        if args.command == "compose-facts":
            old_keys = json.loads(args.old_keys.read_text(encoding="utf-8"))
            found, secrets = compose_facts(json.load(sys.stdin), old_keys)
            write_env_file(args.env_out, secrets)
            for name, value in found.items():
                print(f"{name}={value}")
        elif args.command == "lock":
            take_lock(args.data, args.run, args.host, args.pid, args.replace)
        elif args.command == "unlock":
            release_lock(args.data, args.run or "", force=args.force)
        elif args.command == "preflight":
            for name, value in preflight(args.data).items():
                print(f"{name}={value}")
        elif args.command == "scan":
            wait_ready(args.src, timeout=args.health_timeout)
            src = MinioStore(
                args.src, *credentials("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD")
            )
            if args.check_only:
                plans = scan(src, args.latest_only, retry_command=args.retry_command)
                count = sum(len(plan.sizes) for plan in plans)
                log(f"pre-check passed: {count} objects in {len(plans)} buckets.")
            else:
                scan_to_plan(
                    src,
                    args.data,
                    args.run,
                    latest_only=args.latest_only,
                    retry_command=args.retry_command,
                )
        elif args.command == "prepare-target":
            prepare_target(args.data, args.source, args.target)
        elif args.command == "copy":
            plans = read_plan(args.data, args.run)
            wait_ready(args.src)
            wait_ready(args.dst)
            src = MinioStore(
                args.src, *credentials("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD")
            )
            dst = MinioStore(
                args.dst,
                *credentials("ROOT_ACCESS_KEY_ID", "ROOT_SECRET_ACCESS_KEY"),
            )
            run_copy(src, dst, args.data, plans=plans, run=args.run)
        elif args.command == "swap":
            swap(args.data, run=args.run)
        elif args.command == "restore-legacy":
            restore_legacy(args.data)
        elif args.command == "remove-legacy":
            remove_legacy(args.data)
    except LockHeld as exc:
        # A lock file that is not readable still names a holder, so the script
        # shows how to remove it.
        holder = {**exc.holder, "run": exc.holder.get("run") or "unknown"}
        for name in ("run", "host", "pid", "started"):
            value = str(holder.get(name) or "")
            if value and not any(c in value for c in "\r\n\0"):
                print(f"holder_{name}={value}")
        log(str(exc))
        return 3
    except Refusal as exc:
        log(str(exc))
        return 3
    except (MigrationError, StoreError) as exc:
        log(str(exc))
        return 1
    except OSError as exc:
        if exc.errno in OUT_OF_SPACE:
            log(
                f"the volume is full ({exc}). /data/{OBJECTS} is unchanged unless"
                " a swap was under way; make room on the volume and run the"
                " migration again."
            )
        else:
            log(f"stopped: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
