"""Fetch the URL-pinned wheels of uv.lock once per Backend CI run.

uv installs a direct-URL dependency (en-core-web-sm, a GitHub release asset)
from its URL on every `uv sync`, so each backend job used to download it
again, and a GitHub 503 failed the job. The plan job now fetches each such
wheel once (bounded retries), and every backend job installs that copy
offline after `uv sync --no-install-package`.

The only trust anchor is the hash uv.lock records for the wheel at the tested
commit. A URL wheel carries no digest of its own: a missing, ambiguous or
malformed lock entry fails, as does any byte stream (cache restore, artifact,
download) whose sha256 differs from the lock. Consumers never download.

BUILT packages publish only an sdist for the runners' platform (hdbscan: about
67 s to compile in every shard whose uv cache missed). With --build, the plan
job builds each one once: it downloads the sdist, checks its sha256 against
uv.lock, builds a wheel, and stages it with the URL wheels. uv.lock holds no
wheel hash for these, so a wheel restored from the Actions cache is checked
only for its name, version, tag and metadata. That is the trust uv itself
gives a source-built wheel from its own cache. Consumers pin the staged bytes
by their sha256, and `check` imports the package after the install.

  lock_wheels.py key [--build] LOCK          print the cache key (key=...)
  lock_wheels.py fetch [--build] LOCK CACHE OUT
                                             verify CACHE or download (and build), copy to OUT
  lock_wheels.py requirements [--skip-built] LOCK DIR REQ
                                             verify DIR (no network), write REQ
  lock_wheels.py check [--require-built] LOCK PYTHON
                                             installed versions equal the lock
  lock_wheels.py skip-torch-cuda LOCK        print Torch/CUDA package names in LOCK
"""

import argparse
import dataclasses
import hashlib
import http.client
import io
import json
import os
import pathlib
import platform
import posixpath
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime

# The direct-URL packages the backend jobs install. Each must stay a
# `source = { url = ... }` entry with exactly one wheel in uv.lock.
PACKAGES = ("en-core-web-sm",)
# PyPI packages with no wheel for the runners, as {distribution: import name}.
# Remove one when it ships a manylinux wheel (test_lock_wheels.py fails then).
BUILT = {"hdbscan": "hdbscan"}
# Torch/CUDA wheels in core-backend[ml] (~2.6 GiB on Linux x86_64) needed only
# by the agentic_eval shard suite (test_image_evals.py); every other backend
# job skips them with --no-install-package so uv sync stays fast and cacheable.
TORCH_CUDA_EXACT = frozenset(
    {"torch", "torchvision", "torchmetrics", "torch-fidelity", "triton"}
)
TORCH_CUDA_PREFIXES = ("nvidia-", "cuda-")
# The host uv already downloads these from (its redirects included). No new hosts.
HOST = "github.com"
SDIST_HOST = "files.pythonhosted.org"
REGISTRY = "https://pypi.org/simple"
BUILD_TIMEOUT_SECONDS = 240
# setup.sh lists the BUILT packages its sync skipped here, inside the venv.
SKIPPED_MARKER = "skipped-built-packages"
ATTEMPTS = 5
BACKOFF_SECONDS = (5, 10, 20, 40)
# Per socket operation, and for the whole fetch including pauses; the plan
# job's timeout leaves room for this on top of the Temporal prefetch.
READ_TIMEOUT_SECONDS = 30
DEADLINE_SECONDS = 180
CHUNK = 1 << 20
# With any 5xx, the HTTP statuses worth retrying: GitHub may answer
# throttling with 403 as well as 429, and 408 is a timeout. A 404 or 410
# (asset moved or deleted) cannot change on retry and fails at once.
RETRY_STATUSES = frozenset({403, 408, 429})
WHEEL_NAME = re.compile(r"[A-Za-z0-9_.+-]+\.whl")
# Dev-push artifact fallback for refs outside the dev cache scope (merge_group).
# Follows fetch_migrated_db.py's trust model: only a push to dev of this
# repository by Backend CI whose plan job succeeded and created the artifact
# while it ran. Every extracted wheel is re-verified against uv.lock / built_ok.
WORKFLOW = ".github/workflows/backend-ci.yml"
PRODUCER_JOB = "plan"
ARTIFACT_CANDIDATES = 5
ARTIFACT_MAX_BYTES = 128 << 20
ARTIFACT_API_TIMEOUT_SECONDS = 30
ARTIFACT_JOB_PAGES = 2


class LockError(Exception):
    """uv.lock does not pin the wheel unambiguously."""


class WheelError(Exception):
    """A wheel is missing, could not be fetched, or does not match the lock."""


@dataclasses.dataclass(frozen=True)
class Locked:
    name: str
    version: str
    url: str
    sha256: str
    filename: str


def say(message, stream=None):
    stream = stream or sys.stdout
    stream.write(message + "\n")
    stream.flush()


def _normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _wheel_names(filename, name, version):
    if not WHEEL_NAME.fullmatch(filename):
        return False
    fields = filename.removesuffix(".whl").split("-")
    if len(fields) not in (5, 6):
        return False
    return _normalize(fields[0]) == name and fields[1] == version


def _entry(lock_text, name):
    try:
        lock = tomllib.loads(lock_text)
    except tomllib.TOMLDecodeError as exc:
        raise LockError(f"uv.lock is not TOML: {exc}") from exc
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise LockError("uv.lock has no [[package]] entries")
    entries = [p for p in packages if isinstance(p, dict) and p.get("name") == name]
    if len(entries) != 1:
        raise LockError(f"uv.lock has {len(entries)} entries for {name}, not 1")
    return entries[0]


def locked(lock_text, name):
    entry = _entry(lock_text, name)
    source = entry.get("source")
    if not isinstance(source, dict) or set(source) != {"url"}:
        raise LockError(f"{name} is not a direct-URL source in uv.lock")
    url = source["url"]
    wheels = entry.get("wheels")
    if not isinstance(wheels, list) or len(wheels) != 1:
        raise LockError(f"{name} must lock exactly one wheel")
    (wheel,) = wheels
    if not isinstance(wheel, dict) or wheel.get("url") != url:
        raise LockError(f"{name}'s locked wheel URL is not its source URL")
    digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(wheel.get("hash", "")))
    if digest is None:
        raise LockError(f"{name}'s locked wheel has no sha256 hash")
    version = entry.get("version")
    if not isinstance(version, str) or not version:
        raise LockError(f"{name} has no locked version")
    parts = urllib.parse.urlsplit(url)
    remote = parts.scheme == "https" and parts.netloc == HOST
    if not remote or parts.query or parts.fragment:
        raise LockError(f"{name}'s locked URL is not an https://{HOST}/ asset")
    filename = posixpath.basename(parts.path)
    if not _wheel_names(filename, name, version):
        raise LockError(f"{name}'s locked URL does not name its {version} wheel")
    return Locked(name, version, url, digest.group(1), filename)


def locked_all(lock_path):
    text = lock_path.read_text(encoding="utf-8")
    return [locked(text, name) for name in PACKAGES]


def _stem(name):
    return _normalize(name).replace("-", "_")


def built(lock_text, name):
    """The PyPI sdist uv.lock pins for a BUILT package."""
    entry = _entry(lock_text, name)
    if entry.get("source") != {"registry": REGISTRY}:
        raise LockError(f"{name} is not a {REGISTRY} package in uv.lock")
    sdist = entry.get("sdist")
    if not isinstance(sdist, dict):
        raise LockError(f"{name} has no locked sdist")
    digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(sdist.get("hash", "")))
    if digest is None:
        raise LockError(f"{name}'s locked sdist has no sha256 hash")
    version = entry.get("version")
    if not isinstance(version, str) or not version:
        raise LockError(f"{name} has no locked version")
    url = str(sdist.get("url", ""))
    parts = urllib.parse.urlsplit(url)
    remote = parts.scheme == "https" and parts.netloc == SDIST_HOST
    if not remote or parts.query or parts.fragment:
        raise LockError(f"{name}'s locked sdist is not an https://{SDIST_HOST}/ file")
    filename = posixpath.basename(parts.path)
    if filename != f"{_stem(name)}-{version}.tar.gz":
        raise LockError(f"{name}'s locked sdist URL does not name its {version} sdist")
    return Locked(name, version, url, digest.group(1), filename)


def built_all(lock_path):
    """The BUILT packages uv.lock still has (test_lock_wheels.py pins them)."""
    text = lock_path.read_text(encoding="utf-8")
    names = {p.get("name") for p in tomllib.loads(text).get("package", [])}
    return [built(text, name) for name in BUILT if name in names]


def torch_cuda_packages(lock_text):
    """Sorted package names in ``uv.lock`` belonging to the Torch/CUDA stack."""
    try:
        lock = tomllib.loads(lock_text)
    except tomllib.TOMLDecodeError as exc:
        raise LockError(f"uv.lock is not TOML: {exc}") from exc
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise LockError("uv.lock has no [[package]] entries")
    found = set()
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = pkg.get("name")
        if not isinstance(name, str):
            continue
        if name in TORCH_CUDA_EXACT or name.startswith(TORCH_CUDA_PREFIXES):
            found.add(name)
    return sorted(found)


def torch_cuda_all(lock_path):
    """Sorted Torch/CUDA package names locked in ``lock_path``."""
    return torch_cuda_packages(lock_path.read_text(encoding="utf-8"))


def skipped(python):
    """Packages setup.sh recorded as skipped by its sync: the job must install them."""
    marker = pathlib.Path(python).parent.parent / SKIPPED_MARKER
    return set(marker.read_text().split()) if marker.is_file() else set()


def wheel_tag():
    """The tag of a wheel this interpreter builds, such as cp312-cp312-linux_x86_64."""
    python = f"cp{sys.version_info.major}{sys.version_info.minor}"
    return f"{python}-{python}-{re.sub(r'[-.]', '_', sysconfig.get_platform())}"


def wheel_name(item):
    return f"{_stem(item.name)}-{item.version}-{wheel_tag()}.whl"


def built_ok(path, item):
    """A wheel of the locked name and version, tagged for this interpreter."""
    if path.is_symlink() or not path.is_file() or path.name != wheel_name(item):
        return False
    try:
        with zipfile.ZipFile(path) as wheel:
            info = wheel.read(f"{_stem(item.name)}-{item.version}.dist-info/METADATA")
        headers = info.decode().split("\n\n", 1)[0]
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError):
        return False
    fields = dict(re.findall(r"^(Name|Version): *(.+?)\s*$", headers, re.MULTILINE))
    name = _normalize(fields.get("Name", ""))
    return name == item.name and fields.get("Version") == item.version


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verified(path, item):
    if path.is_symlink() or not path.is_file():
        return False
    return sha256(path) == item.sha256


def key(items, built_items=()):
    lines = [f"{i.name} {i.version} {i.url} sha256:{i.sha256}\n" for i in items]
    if not built_items:
        digest = hashlib.sha256("".join(lines).encode()).hexdigest()
        return f"backend-lock-wheels-v1-{digest}"
    # Its own prefix: a URL-wheels-only cache under this key would never
    # gain the built wheel (a hit is never saved again).
    libc = "-".join(platform.libc_ver()) or "nolibc"
    lines += [
        f"built {i.name} {i.version} {i.url} sha256:{i.sha256} {wheel_tag()} {libc}\n"
        for i in built_items
    ]
    digest = hashlib.sha256("".join(lines).encode()).hexdigest()
    return f"backend-lock-wheels-built-v1-{digest}"


def _permanent(exc):
    """An HTTP answer that a retry cannot change, such as 404 or 410."""
    if not isinstance(exc, urllib.error.HTTPError):
        return False
    return exc.code not in RETRY_STATUSES and not 500 <= exc.code <= 599


def download(
    item, partial, *, opener=urllib.request.urlopen, sleep=time.sleep, clock=None
):
    """Write the asset to `partial`, retrying transient failures only."""
    clock = clock or time.monotonic
    deadline = clock() + DEADLINE_SECONDS
    headers = {"User-Agent": "backend-ci-lock-wheels"}
    request = urllib.request.Request(item.url, headers=headers)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with opener(request, timeout=READ_TIMEOUT_SECONDS) as response:
                with partial.open("wb") as out:
                    while chunk := response.read(CHUNK):
                        if clock() > deadline:
                            raise TimeoutError("deadline passed mid-transfer")
                        out.write(chunk)
            return
        except (OSError, http.client.HTTPException) as exc:
            # urllib.error.URLError/HTTPError and socket timeouts are OSErrors.
            partial.unlink(missing_ok=True)
            if _permanent(exc):
                message = f"{item.filename}: {exc}; not retried"
                raise WheelError(message) from exc
            delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS)) - 1]
            if attempt == ATTEMPTS or clock() + delay > deadline:
                message = f"{item.filename}: {attempt} attempts failed; last: {exc}"
                raise WheelError(message) from exc
            say(f"::warning::{item.filename} attempt {attempt}/{ATTEMPTS}: {exc}")
            sleep(delay)


def fetch(items, cache, out, **transport):
    cache.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise WheelError(f"{out} must start empty")
    for item in items:
        cached = cache / item.filename
        if cached.exists() or cached.is_symlink():
            if verified(cached, item):
                say(f"Lock wheel cache hit: {item.filename}")
            else:
                # Never used: a restore that does not match the lock is a miss.
                say(f"::warning::{item.filename} cache copy differs from uv.lock")
                cached.unlink()
        if not cached.exists():
            say(f"Lock wheel cache miss: fetching {item.url}")
            partial = cache / (item.filename + ".partial")
            try:
                download(item, partial, **transport)
                if not verified(partial, item):
                    # Integrity, not availability: no retry, nothing kept.
                    got = sha256(partial)
                    raise WheelError(f"{item.filename} sha256 {got} is not uv.lock's")
                partial.replace(cached)
            finally:
                partial.unlink(missing_ok=True)
        shutil.copyfile(cached, out / item.filename)
        if not verified(out / item.filename, item):
            raise WheelError(f"{item.filename} changed while staging")
        say(f"Verified {item.filename} against uv.lock sha256:{item.sha256}")


def pip_wheel(sdist, out):
    """Build `sdist` into `out` with this interpreter's pip (isolated PEP 517)."""
    command = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-cache-dir"]
    command += ["--disable-pip-version-check", "--wheel-dir", str(out), str(sdist)]
    subprocess.run(command, check=True, timeout=BUILD_TIMEOUT_SECONDS)


def build(items, cache, out, *, builder=pip_wheel, **transport):
    """Stage a wheel of each BUILT sdist in OUT: from CACHE, or built here."""
    cache.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    for item in items:
        cached = cache / wheel_name(item)
        if cached.exists() or cached.is_symlink():
            if built_ok(cached, item):
                say(f"Built wheel cache hit: {cached.name}")
            else:
                say(
                    f"::warning::{cached.name} cache copy is not {item.name} {item.version}"
                )
                cached.unlink()
        if not cached.exists():
            say(f"Built wheel cache miss: building {item.url}")
            started = time.monotonic()
            with tempfile.TemporaryDirectory(dir=cache) as work:
                sdist = pathlib.Path(work) / item.filename
                download(item, sdist, **transport)
                if not verified(sdist, item):
                    # Integrity, not availability: nothing is built or kept.
                    got = sha256(sdist)
                    raise WheelError(f"{item.filename} sha256 {got} is not uv.lock's")
                wheels = pathlib.Path(work) / "wheels"
                try:
                    builder(sdist, wheels)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise WheelError(f"{item.filename} did not build: {exc}") from exc
                made = wheels / cached.name
                if not built_ok(made, item):
                    found = sorted(p.name for p in wheels.glob("*"))
                    raise WheelError(
                        f"{item.filename} built {found}, not {cached.name}"
                    )
                made.replace(cached)
            seconds = time.monotonic() - started
            say(f"Built {cached.name} in {seconds:.0f}s from sha256:{item.sha256}")
        shutil.copyfile(cached, out / cached.name)
        if not built_ok(out / cached.name, item):
            raise WheelError(f"{cached.name} changed while staging")
        say(f"Staged {cached.name} for every backend job of this run")


def requirements(items, directory, built_items=()):
    lines = []
    for item in items:
        path = directory / item.filename
        if not path.is_file():
            raise WheelError(f"{path} is missing; this job never downloads it")
        if not verified(path, item):
            raise WheelError(f"{path} does not match uv.lock sha256:{item.sha256}")
        uri = path.resolve().as_uri()
        lines.append(f"{item.name} @ {uri} --hash=sha256:{item.sha256}\n")
    for item in built_items:
        # A run staged none when its plan did not build (other workflows);
        # `check` then decides whether the sync had to install it itself.
        found = sorted(directory.glob(f"{_stem(item.name)}-*.whl"))
        if not found:
            continue
        path = directory / wheel_name(item)
        if found != [path] or not built_ok(path, item):
            names = [p.name for p in found]
            raise WheelError(f"{directory} holds {names}, not a verified {path.name}")
        # uv.lock has no hash for a wheel built in this run: pin its bytes.
        uri = path.resolve().as_uri()
        lines.append(f"{item.name} @ {uri} --hash=sha256:{sha256(path)}\n")
    return "".join(lines)


# Prints nothing when the package is absent; fails when it does not import.
BUILT_PROBE = """import importlib, importlib.metadata as m, sys
try:
    found = m.version(sys.argv[1])
except m.PackageNotFoundError:
    sys.exit(0)
importlib.import_module(sys.argv[2])
print(found)
"""


def check_built(items, python, *, required):
    # The marker also binds callers that pass no flag (the GCE shard workflow).
    marked = skipped(python)
    for item in items:
        required_here = required or item.name in marked
        command = [python, "-I", "-c", BUILT_PROBE, item.name, BUILT[item.name]]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        lines = result.stdout.strip().splitlines()
        found = lines[-1] if lines else ""
        if result.returncode != 0:
            detail = result.stderr.strip()[-2000:]
            raise WheelError(f"{item.name} is installed but does not import: {detail}")
        if not found and required_here:
            raise WheelError(f"{item.name} is not installed; this job never builds it")
        if not found:
            say(f"{item.name} is not part of this job's sync")
        elif found != item.version:
            raise WheelError(
                f"{item.name} installed {found}, uv.lock pins {item.version}"
            )
        else:
            say(f"{item.name} {found} installed and imports")


def check(items, python):
    probe = "import importlib.metadata as m, sys; print(m.version(sys.argv[1]))"
    for item in items:
        command = [python, "-I", "-c", probe, item.name]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        found = result.stdout.strip()
        if result.returncode != 0 or found != item.version:
            detail = result.stderr.strip()
            raise WheelError(
                f"{item.name} installed {found or 'nothing'}, uv.lock pins "
                f"{item.version}: {detail}"
            )
        say(f"{item.name} {found} installed from the verified lock wheel")


def _instant(value):
    """Parse an API timestamp with timezone; None for anything else."""
    if not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _api(endpoint):
    """Bounded read of the GitHub REST API; never forwards API bodies to logs."""
    return subprocess.run(
        ["gh", "api", endpoint],
        capture_output=True,
        check=True,
        timeout=ARTIFACT_API_TIMEOUT_SECONDS,
    ).stdout


def _read_jobs(root, run_id, *, api=_api):
    """All jobs of a run's latest attempt, or None unless every page was read."""
    jobs = []
    for page in range(1, ARTIFACT_JOB_PAGES + 1):
        reply = json.loads(
            api(f"{root}/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}")
        )
        if not isinstance(reply, dict):
            return None
        listed_jobs, total = reply.get("jobs"), reply.get("total_count")
        if not isinstance(listed_jobs, list) or type(total) is not int:
            return None
        jobs += listed_jobs
        if len(jobs) >= total:
            return jobs
        if not listed_jobs:
            return None
    return None


def listed_artifact(artifact, name):
    """Pre-filter a listed artifact to non-expired dev runs of this repository."""
    origin = artifact.get("workflow_run") or {}
    return (
        artifact.get("name") == name
        and not artifact.get("expired")
        and origin.get("head_branch") == "dev"
        and origin.get("repository_id") is not None
        and origin.get("head_repository_id") == origin.get("repository_id")
    )


def trusted_artifact_run(run, repository, jobs, artifact):
    """True only when a dev push of Backend CI in this repo produced the artifact."""
    if not (
        isinstance(run, dict)
        and run.get("event") == "push"
        and run.get("head_branch") == "dev"
        and run.get("path") == WORKFLOW
        and (run.get("head_repository") or {}).get("full_name") == repository
        and (run.get("repository") or {}).get("full_name") == repository
    ):
        return False
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        return False
    matched = [job for job in jobs if job.get("name") == PRODUCER_JOB]
    if len(matched) != 1:
        return False
    job = matched[0]
    if (
        type(job.get("run_id")) is not int
        or job["run_id"] != run.get("id")
        or job.get("status") != "completed"
        or job.get("conclusion") != "success"
    ):
        return False
    created = _instant(artifact.get("created_at"))
    started = _instant(job.get("started_at"))
    finished = _instant(job.get("completed_at"))
    return None not in (created, started, finished) and started <= created <= finished


def unpack_saved_artifact(raw, digest, items, built_items, cache):
    """Verify and unpack a saved dev-push lock-wheels archive into ``cache``."""
    if digest != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise WheelError("saved artifact digest mismatch")
    cache.mkdir(parents=True, exist_ok=True)
    expected_urls = {item.filename: item for item in items}
    expected_built = {wheel_name(item): item for item in built_items}
    expected_names = set(expected_urls) | set(expected_built)
    restored = []
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if not members:
            raise WheelError("saved artifact is empty")
        if sum(member.file_size for member in members) > ARTIFACT_MAX_BYTES:
            raise WheelError("saved artifact too large")
        names = [member.filename for member in members]
        if any(not WHEEL_NAME.fullmatch(name) for name in names):
            raise WheelError("unexpected entry in saved artifact")
        if len(set(names)) != len(names) or set(names) != expected_names:
            raise WheelError("saved artifact wheels do not match uv.lock")
        with tempfile.TemporaryDirectory(dir=cache) as work:
            staged = {}
            for member in members:
                target = pathlib.Path(work) / member.filename
                target.write_bytes(archive.read(member))
                if member.filename in expected_urls:
                    if not verified(target, expected_urls[member.filename]):
                        raise WheelError(
                            f"saved artifact {member.filename} sha256 differs from uv.lock"
                        )
                elif not built_ok(target, expected_built[member.filename]):
                    raise WheelError(
                        f"saved artifact {member.filename} failed built wheel checks"
                    )
                staged[member.filename] = target
            for name, target in sorted(staged.items()):
                target.replace(cache / name)
                restored.append(name)
    return restored


def _cache_complete(items, built_items, cache):
    return all(verified(cache / item.filename, item) for item in items) and all(
        built_ok(cache / wheel_name(item), item) for item in built_items
    )


def restore_saved_artifact(
    artifact_key, items, built_items, cache, *, api=_api, environ=None
):
    """On cache miss, populate ``cache`` from the newest verified dev-push artifact.

    Fail-open: any API error or rejected artifact returns [] so ``fetch`` and
    ``build`` fall back to downloading and compiling from the pinned lock.
    """
    if _cache_complete(items, built_items, cache):
        return []
    env = os.environ if environ is None else environ
    repository = env.get("GITHUB_REPOSITORY", "")
    if not repository or not env.get("GH_TOKEN"):
        return []
    root = f"repos/{repository}/actions"
    try:
        listing = json.loads(api(f"{root}/artifacts?name={artifact_key}&per_page=100"))
        candidates = sorted(
            (
                a
                for a in listing.get("artifacts", [])
                if listed_artifact(a, artifact_key)
            ),
            key=lambda a: (a.get("created_at", ""), a.get("id", 0)),
            reverse=True,
        )
        for artifact in candidates[:ARTIFACT_CANDIDATES]:
            run_id = int(artifact["workflow_run"]["id"])
            run = json.loads(api(f"{root}/runs/{run_id}"))
            jobs = _read_jobs(root, run_id, api=api)
            if not trusted_artifact_run(run, repository, jobs, artifact):
                continue
            if int(artifact.get("size_in_bytes", 0)) > ARTIFACT_MAX_BYTES:
                continue
            raw = api(f"{root}/artifacts/{int(artifact['id'])}/zip")
            try:
                restored = unpack_saved_artifact(
                    raw, artifact.get("digest", ""), items, built_items, cache
                )
            except WheelError as exc:
                say(f"Lock wheel saved artifact from dev run {run_id} rejected ({exc})")
                continue
            say(
                f"Lock wheel saved artifact hit from dev run {run_id}: "
                f"{', '.join(restored)}"
            )
            return restored
        say(
            f"Lock wheel saved artifact miss for {artifact_key}; "
            "falling back to direct fetch/build"
        )
    except Exception as exc:  # noqa: BLE001 - fallback must never fail the plan
        reason = str(exc) if isinstance(exc, WheelError) else type(exc).__name__
        say(
            f"Lock wheel saved artifact unavailable ({reason}); "
            "falling back to direct fetch/build"
        )
    return []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("key")
    command.add_argument("--build", action="store_true")
    command.add_argument("lock", type=pathlib.Path)
    command = commands.add_parser("fetch")
    command.add_argument("--build", action="store_true")
    for name in ("lock", "cache", "out"):
        command.add_argument(name, type=pathlib.Path)
    command = commands.add_parser("requirements")
    command.add_argument("--skip-built", action="store_true")
    for name in ("lock", "directory", "output"):
        command.add_argument(name, type=pathlib.Path)
    command = commands.add_parser("check")
    command.add_argument("--require-built", action="store_true")
    command.add_argument("lock", type=pathlib.Path)
    command.add_argument("python")
    command = commands.add_parser("skip-torch-cuda")
    command.add_argument("lock", type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "skip-torch-cuda":
            for name in torch_cuda_all(args.lock):
                say(name)
            return 0
        items = locked_all(args.lock)
        if args.command == "key":
            say(f"key={key(items, built_all(args.lock) if args.build else ())}")
        elif args.command == "fetch":
            built_items = built_all(args.lock) if args.build else ()
            restore_saved_artifact(
                key(items, built_items), items, built_items, args.cache
            )
            fetch(items, args.cache, args.out)
            if args.build:
                build(built_items, args.cache, args.out)
        elif args.command == "requirements":
            built_items = () if args.skip_built else built_all(args.lock)
            text = requirements(items, args.directory, built_items)
            args.output.write_text(text)
        else:
            check(items, args.python)
            check_built(built_all(args.lock), args.python, required=args.require_built)
    except (LockError, WheelError, OSError) as exc:
        say(f"::error::{exc}", sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
