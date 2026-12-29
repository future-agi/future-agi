"""Credential-free checks for the once-per-run lock wheel fetch, fail-closed paths
included, and for the workflow wiring that keeps every backend `uv sync` off
the network for those wheels. Synthetic locks and wheels only: no download."""

import hashlib
import importlib.util
import io
import itertools
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
import urllib.error
import zipfile
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "futureagi/.ci/lock_wheels.py"
SPEC = importlib.util.spec_from_file_location("lock_wheels", SCRIPT)
lock_wheels = importlib.util.module_from_spec(SPEC)
sys.modules["lock_wheels"] = lock_wheels
SPEC.loader.exec_module(lock_wheels)

NAME = "en-core-web-sm"
URL = (
    "https://github.com/explosion/spacy-models/releases/download/"
    "en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl"
)
WHEEL = b"synthetic wheel bytes\n"
DIGEST = hashlib.sha256(WHEEL).hexdigest()
REGISTRY = '{ registry = "https://pypi.org/simple" }'


def row(url=URL, digest="sha256:" + DIGEST):
    return f'{{ url = "{url}", hash = "{digest}" }}'


def package(name, version, source, wheels=""):
    lines = ["", "[[package]]", f'name = "{name}"', f'version = "{version}"']
    lines += [f"source = {source}", f"wheels = {wheels}" if wheels else ""]
    return "\n".join(lines) + "\n"


def lock_text(
    *, name=NAME, version="3.8.0", source=None, wheels=None, extra_entry=False
):
    source = source if source is not None else f'{{ url = "{URL}" }}'
    wheels = wheels if wheels is not None else f"[\n    {row()},\n]"
    entry = package(name, version, source, wheels)
    other = package("other", "1.0", REGISTRY)
    return "version = 1\n" + entry + other + (entry if extra_entry else "")


class Opener:
    """Stands in for urllib: replays failures, then serves `body`."""

    def __init__(self, body=WHEEL, failures=()):
        self.body, self.failures, self.calls = body, list(failures), []

    def __call__(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        if self.failures:
            raise self.failures.pop(0)
        return io.BytesIO(self.body)


class LockParsingTest(unittest.TestCase):
    def test_a_well_formed_entry_yields_the_lock_hash_and_wheel_name(self):
        item = lock_wheels.locked(lock_text(), NAME)
        self.assertEqual(item.url, URL)
        self.assertEqual(item.sha256, DIGEST)
        self.assertEqual(item.version, "3.8.0")
        self.assertEqual(item.filename, "en_core_web_sm-3.8.0-py3-none-any.whl")

    def test_anything_but_one_unambiguous_hashed_github_wheel_fails_closed(self):
        other_url = URL.replace("3.8.0-py3", "3.7.1-py3")
        md5 = "md5:" + DIGEST[:32]
        short = "sha256:" + DIGEST[:63]
        for label, text in {
            "absent": lock_text(name="en-core-web-md"),
            "duplicated": lock_text(extra_entry=True),
            "registry source": lock_text(source=REGISTRY),
            "no wheels": lock_text(wheels="[]"),
            "two wheels": lock_text(wheels=f"[{row()}, {row()}]"),
            "wheel is not the source": lock_text(wheels=f"[{row(other_url)}]"),
            "no hash": lock_text(wheels=f'[{{ url = "{URL}" }}]'),
            "not sha256": lock_text(wheels=f"[{row(digest=md5)}]"),
            "short hash": lock_text(wheels=f"[{row(digest=short)}]"),
            "other version": lock_text(version="3.7.1"),
            "not toml": "[[package]\n",
        }.items():
            with self.subTest(label):
                with self.assertRaises(lock_wheels.LockError):
                    lock_wheels.locked(text, NAME)

    def test_a_lock_pointing_at_another_host_or_scheme_is_refused(self):
        for url in (
            URL.replace("https://github.com/", "https://example.com/"),
            URL.replace("https://", "http://"),
            URL + "?download=1",
            URL.replace("en_core_web_sm-3.8.0-py3", "other_model-3.8.0-py3"),
        ):
            with self.subTest(url):
                text = lock_text().replace(URL, url)
                with self.assertRaises(lock_wheels.LockError):
                    lock_wheels.locked(text, NAME)

    def test_the_key_moves_with_the_locked_hash(self):
        first = lock_wheels.key([lock_wheels.locked(lock_text(), NAME)])
        other = lock_text().replace(DIGEST, "0" * 64)
        second = lock_wheels.key([lock_wheels.locked(other, NAME)])
        self.assertRegex(first, r"^backend-lock-wheels-v1-[0-9a-f]{64}$")
        self.assertNotEqual(first, second)


class RealLockTest(unittest.TestCase):
    def test_every_prefetched_package_is_pinned_by_the_real_lock(self):
        # Parses futureagi/uv.lock as CI does; the expected hash is never
        # restated here, only its presence and shape.
        items = lock_wheels.locked_all(ROOT / "futureagi/uv.lock")
        self.assertEqual([i.name for i in items], list(lock_wheels.PACKAGES))
        pyproject = (ROOT / "futureagi/pyproject.toml").read_text()
        for item in items:
            self.assertIn(f'"{item.name} @ {item.url}"', pyproject)

    def test_no_other_direct_url_wheel_is_left_on_the_network(self):
        lock = tomllib.loads((ROOT / "futureagi/uv.lock").read_text())
        sources = {p["name"]: p.get("source", {}) for p in lock["package"]}
        urls = sorted(name for name, src in sources.items() if set(src) == {"url"})
        self.assertEqual(urls, sorted(lock_wheels.PACKAGES))


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.cache, self.out = root / "cache", root / "out"
        self.items = [lock_wheels.locked(lock_text(), NAME)]
        self.filename = self.items[0].filename
        self.sleeps = []

    def fetch(self, opener, clock=None):
        lock_wheels.fetch(
            self.items,
            self.cache,
            self.out,
            opener=opener,
            sleep=self.sleeps.append,
            clock=clock or (lambda: 0.0),
        )

    def assertNothingKept(self):
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), [])
        self.assertFalse((self.out / self.filename).exists())

    def test_cold_fetch_downloads_once_verifies_and_stages(self):
        opener = Opener()
        self.fetch(opener)
        self.assertEqual(opener.calls, [(URL, lock_wheels.READ_TIMEOUT_SECONDS)])
        self.assertEqual((self.cache / self.filename).read_bytes(), WHEEL)
        self.assertEqual((self.out / self.filename).read_bytes(), WHEEL)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [self.filename])

    def test_warm_cache_is_verified_and_used_without_network(self):
        self.cache.mkdir()
        (self.cache / self.filename).write_bytes(WHEEL)
        opener = Opener()
        self.fetch(opener)
        self.assertEqual(opener.calls, [])
        self.assertEqual((self.out / self.filename).read_bytes(), WHEEL)

    def test_a_cache_copy_that_differs_from_the_lock_is_never_used(self):
        self.cache.mkdir()
        (self.cache / self.filename).write_bytes(b"tampered")
        opener = Opener()
        self.fetch(opener)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual((self.out / self.filename).read_bytes(), WHEEL)

    def test_transient_failures_are_retried_with_backoff(self):
        opener = Opener(
            failures=[
                urllib.error.HTTPError(URL, 503, "Service Unavailable", {}, None),
                ConnectionResetError("refused stream"),
                TimeoutError("read timed out"),
            ]
        )
        self.fetch(opener)
        self.assertEqual(len(opener.calls), 4)
        self.assertEqual(self.sleeps, list(lock_wheels.BACKOFF_SECONDS[:3]))
        self.assertEqual((self.out / self.filename).read_bytes(), WHEEL)

    def test_rate_limits_and_server_errors_are_retried(self):
        failures = [
            urllib.error.HTTPError(URL, code, "transient", {}, None)
            for code in (403, 429, 408, 502)
        ]
        opener = Opener(failures=failures)
        self.fetch(opener)
        self.assertEqual(len(opener.calls), 5)
        self.assertEqual((self.out / self.filename).read_bytes(), WHEEL)

    def test_a_permanent_http_answer_fails_at_once_without_retry(self):
        for code in (400, 404, 410):
            with self.subTest(code=code):
                self.sleeps.clear()
                error = urllib.error.HTTPError(URL, code, "permanent", {}, None)
                opener = Opener(failures=[error])
                with self.assertRaises(lock_wheels.WheelError):
                    self.fetch(opener)
                self.assertEqual(len(opener.calls), 1)
                self.assertEqual(self.sleeps, [])
                self.assertNothingKept()

    def test_retries_are_bounded_and_leave_nothing_behind(self):
        failures = [urllib.error.URLError("503")] * lock_wheels.ATTEMPTS
        opener = Opener(failures=failures)
        with self.assertRaises(lock_wheels.WheelError):
            self.fetch(opener)
        self.assertEqual(len(opener.calls), lock_wheels.ATTEMPTS)
        self.assertEqual(len(self.sleeps), lock_wheels.ATTEMPTS - 1)
        self.assertNothingKept()

    def test_the_wall_clock_deadline_stops_retries_early(self):
        late = lock_wheels.DEADLINE_SECONDS - 1.0
        clock = itertools.chain([0.0], itertools.repeat(late))
        opener = Opener(failures=[urllib.error.URLError("503")] * 2)
        with self.assertRaises(lock_wheels.WheelError):
            self.fetch(opener, clock=clock.__next__)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertNothingKept()

    def test_a_download_that_differs_from_the_lock_fails_without_retry(self):
        opener = Opener(body=b"some other asset")
        with self.assertRaises(lock_wheels.WheelError):
            self.fetch(opener)
        self.assertEqual(len(opener.calls), 1)
        self.assertNothingKept()

    def test_the_staging_directory_must_start_empty(self):
        self.out.mkdir()
        (self.out / "stray.whl").write_bytes(b"x")
        with self.assertRaises(lock_wheels.WheelError):
            self.fetch(Opener())


class ConsumerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.items = [lock_wheels.locked(lock_text(), NAME)]
        self.wheel = self.dir / self.items[0].filename

    def test_a_verified_artifact_becomes_a_hash_pinned_local_requirement(self):
        self.wheel.write_bytes(WHEEL)
        text = lock_wheels.requirements(self.items, self.dir)
        self.assertEqual(
            text, f"{NAME} @ {self.wheel.resolve().as_uri()} --hash=sha256:{DIGEST}\n"
        )
        self.assertNotIn("github.com", text)

    def test_a_missing_or_corrupt_artifact_never_falls_back_to_a_download(self):
        with self.assertRaises(lock_wheels.WheelError):
            lock_wheels.requirements(self.items, self.dir)
        self.wheel.write_bytes(b"corrupt")
        with self.assertRaises(lock_wheels.WheelError):
            lock_wheels.requirements(self.items, self.dir)

    def test_the_installed_version_must_be_the_locked_one(self):
        python = self.dir / "python"
        for printed, ok in (("3.8.0", True), ("3.7.1", False), ("", False)):
            with self.subTest(printed=printed):
                python.write_text(f"#!/bin/sh\necho '{printed}'\n")
                python.chmod(0o755)
                if ok:
                    lock_wheels.check(self.items, str(python))
                else:
                    with self.assertRaises(lock_wheels.WheelError):
                        lock_wheels.check(self.items, str(python))

    def test_the_command_line_reports_errors_as_a_failed_exit(self):
        lock = self.dir / "uv.lock"
        lock.write_text(lock_text(source=REGISTRY))
        self.assertEqual(lock_wheels.main(["key", str(lock)]), 1)


def jobs(workflow):
    body = workflow.split("\njobs:\n", 1)[1]
    names = re.findall(r"^  ([a-z0-9-]+):$", body, re.MULTILINE)
    parts = re.split(r"^  [a-z0-9-]+:$", body, flags=re.MULTILINE)[1:]
    return dict(zip(names, parts, strict=True))


def syncs(text):
    """Every `uv sync` command line, comments excluded."""
    return [
        line.strip()
        for line in text.splitlines()
        if re.search(r"\buv sync\b", line) and not line.strip().startswith("#")
    ]


def selects_lock_wheels(command):
    # en-core-web-sm is in the `pii` extra and the default `dev` group.
    return (
        "--no-dev" not in command
        or "--all-extras" in command
        or re.search(r"--extra[ =]pii\b", command) is not None
    )


class WorkflowWiringTest(unittest.TestCase):
    ACTION = "uses: ./.github/actions/backend-test-packages/lock-wheels\n"

    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        self.jobs = jobs(self.workflow)
        actions = ROOT / ".github/actions/backend-test-packages"
        self.environment = (actions / "environment/action.yml").read_text()
        self.setup = (actions / "environment/setup.sh").read_text()
        self.install = (actions / "lock-wheels/action.yml").read_text()

    def test_every_selecting_sync_skips_the_wheels_and_installs_the_run_copy(self):
        skip = " ".join(f"--no-install-package {name}" for name in lock_wheels.PACKAGES)
        selecting = []
        for name, job in self.jobs.items():
            for command in syncs(job):
                if not selects_lock_wheels(command):
                    continue
                selecting.append(name)
                with self.subTest(job=name, command=command):
                    self.assertIn(skip, command)
                    self.assertIn(self.ACTION, job)
                    self.assertLess(job.index(command), job.index(self.ACTION))
                    self.assertRegex(job, r"\n    needs: \[[^\]]*\bplan\b")
        self.assertCountEqual(
            selecting, ["saml-multiworker", "agentic-eval", "owned-session"]
        )
        # The base-only jobs do not select the wheel; if one starts to, the
        # loop above makes it adopt the same wiring.
        for name in ("update-safety", "slim-smoke"):
            self.assertEqual(syncs(self.jobs[name]), ["run: uv sync --frozen --no-dev"])
        # The shard environment: sync skips, then the composite installs.
        (command,) = syncs(self.setup)
        self.assertIn(skip, command)
        self.assertLess(
            self.environment.index("setup.sh"), self.environment.index(self.ACTION)
        )

    def test_every_sync_of_the_ml_extra_takes_the_run_built_wheel(self):
        skip = " ".join(f"--no-install-package {name}" for name in lock_wheels.BUILT)
        takes = self.ACTION + '        with:\n          built: "true"\n'
        selecting = []
        for name, job in self.jobs.items():
            for command in syncs(job):
                if "--all-extras" not in command and "--extra ml" not in command:
                    continue
                selecting.append(name)
                with self.subTest(job=name, command=command):
                    self.assertIn(skip, command)
                    self.assertIn(takes, job)
                    self.assertLess(job.index(command), job.index(takes))
        self.assertCountEqual(selecting, ["saml-multiworker", "owned-session"])
        # agentic-eval syncs without the ml extra: its install skips the wheel.
        self.assertNotIn('built: "true"', self.jobs["agentic-eval"])
        (command,) = syncs(self.setup)
        self.assertIn(skip, command)
        self.assertIn("lock-wheels\n      with:\n        # ", self.environment)
        self.assertIn('        built: "true"\n', self.environment)
        # Only the plan job builds, and only it keys its cache with --build.
        plan = self.jobs["plan"]
        self.assertIn("lock_wheels.py key --build futureagi/uv.lock", plan)
        self.assertIn("lock_wheels.py fetch --build futureagi/uv.lock", plan)
        for name, job in self.jobs.items():
            if name != "plan":
                self.assertNotIn("--build", job)
        self.assertIn(
            "SKIP_BUILT: ${{ inputs.built != 'true' && '--skip-built' || '' }}",
            self.install,
        )
        self.assertIn(
            "REQUIRE_BUILT: ${{ inputs.built == 'true' && '--require-built' || '' }}",
            self.install,
        )

    def test_a_failed_lock_check_regenerates_the_files_as_a_pr_artifact(self):
        job = self.jobs["slim-smoke"]
        steps = job.split("\n      - ")
        names = [step.split("\n", 1)[0] for step in steps]
        lock = steps[names.index("name: uv.lock matches pyproject.toml and uv.toml")]
        check = steps[
            names.index("name: Requirements exports match uv.lock (drift check)")
        ]
        relock = steps[names.index("name: Re-lock and re-export the dependency files")]
        upload = next(s for s in steps if "name: dependency-lock-patch\n" in s)
        self.assertIn("id: lock-check\n", lock)
        self.assertIn("id: export-check\n", check)
        # Only after a lock or export failure, and only on a same-repository PR
        # run by this workflow: not forks, the merge queue or Retarget proof.
        condition = (
            "        if: failure() && (steps.lock-check.outcome == 'failure'"
            " || steps.export-check.outcome == 'failure')"
            " && github.event_name == 'pull_request'"
            " && github.workflow == 'Backend CI'"
            " && github.event.pull_request.head.repo.full_name == github.repository\n"
        )
        self.assertIn(condition, relock)
        self.assertIn(condition, upload)
        # The re-export runs the check's commands, to the committed paths, so
        # the generated headers match the committed ones.
        check = re.sub(r"\s*\\\n\s*", " ", check)
        for path in ("requirements.txt", "ee/requirements.txt"):
            header = (ROOT / "futureagi" / path).read_text().splitlines()[1]
            command = header.removeprefix("#    ")
            self.assertNotEqual(command, header)
            self.assertIn(f"\n          {command} >/dev/null\n", relock)
            self.assertIn(command.split(" -o ", 1)[0] + ' -o "$RUNNER_TEMP/', check)
        self.assertIn("\n          uv lock\n", relock)
        self.assertIn("files=(uv.lock requirements.txt ee/requirements.txt)\n", relock)
        self.assertIn(
            'git diff --binary -- "${files[@]}"'
            ' > "$RUNNER_TEMP/dependency-lock.patch"\n',
            relock,
        )
        self.assertRegex(upload, r"^uses: actions/upload-artifact@[0-9a-f]{40} ")
        for setting in (
            "path: ${{ runner.temp }}/dependency-lock.patch\n",
            "if-no-files-found: ignore\n",
            "retention-days: 7\n",
        ):
            self.assertIn(setting, upload)
        self.assertLess(job.index(relock), job.index(upload))
        self.assertLess(job.index(upload), job.index("name: Boot Django"))

    def test_jobs_using_the_environment_action_get_the_artifact_from_plan(self):
        for name in ("test", "migrated-database"):
            self.assertRegex(self.jobs[name], r"\n    needs: \[[^\]]*\bplan\b")
        plan = self.jobs["plan"]
        upload = plan.index("name: backend-lock-wheels\n")
        self.assertLess(plan.index("lock_wheels.py fetch"), upload)
        self.assertLess(
            plan.index("lock_wheels.py key"), plan.index("lock_wheels.py fetch")
        )
        self.assertIn("key: ${{ steps.lock-wheels.outputs.key }}", plan)
        self.assertIn("name: backend-lock-wheels\n", self.install)

    def test_the_install_is_offline_hash_checked_and_never_resyncs(self):
        self.assertIn("--offline --no-deps --require-hashes", self.install)
        self.assertIn("lock_wheels.py requirements $SKIP_BUILT uv.lock", self.install)
        self.assertIn("lock_wheels.py check $REQUIRE_BUILT uv.lock", self.install)
        self.assertIn('echo "UV_NO_SYNC=true" >> "$GITHUB_ENV"', self.install)
        self.assertNotIn("lock_wheels.py fetch", self.install)
        self.assertNotIn("github.com", self.install.split("runs:", 1)[1])

    def test_artifact_and_cache_actions_are_pinned_by_sha(self):
        for action in ("cache", "upload-artifact", "download-artifact"):
            for ref in re.findall(rf"uses: actions/{action}@(\S+)", self.install):
                self.assertRegex(ref, r"^[0-9a-f]{40}$")
        tail = self.jobs["plan"].split("lock_wheels.py key", 1)[1]
        plan_lock_steps = tail.split("id: saved-db", 1)[0]
        for ref in re.findall(r"uses: actions/[a-z/-]+@(\S+)", plan_lock_steps):
            self.assertRegex(ref, r"^[0-9a-f]{40}$")


class ImageWiringTest(unittest.TestCase):
    """The backend image installs its extras against uv.lock's hashes, and the
    E2E builds hand it the run's verified wheel instead of downloading it."""

    def setUp(self):
        self.dockerfile = (ROOT / "futureagi/Dockerfile.oss").read_text()
        workflows = ROOT / ".github/workflows"
        self.e2e = jobs((workflows / "e2e-ci.yml").read_text())
        self.cache = (workflows / "e2e-cache.yml").read_text()

    def test_the_extras_install_requires_every_lock_hash(self):
        self.assertNotIn("--no-hashes", self.dockerfile)
        install = self.dockerfile.split("-o /tmp/extras-requirements.txt", 1)[1]
        # --no-config: [tool.uv] constraint-dependencies are `>=` floors that
        # hash mode rejects ("must have their versions pinned with `==`"), as
        # E2E run 45557067322 showed; the exported pins already satisfy them.
        self.assertIn("uv pip install --system --no-config --require-hashes", install)
        self.assertIn("-r /tmp/extras-requirements.txt", install)
        # A placed wheel replaces only its lock URL; the hash line stays.
        self.assertIn('@ file://$wheel #" /tmp/extras-requirements.txt', install)
        copy = self.dockerfile.index("COPY docker/lock-wheels/ /tmp/lock-wheels/\n")
        self.assertLess(copy, self.dockerfile.index("uv export --frozen --no-dev"))
        ignore = ROOT / "futureagi/docker/lock-wheels/.gitignore"
        self.assertIn("*.whl", ignore.read_text().splitlines())

    def test_e2e_fetches_once_and_every_shard_builds_with_that_copy(self):
        fetch = self.e2e["lock-wheels"]
        self.assertLess(
            fetch.index("lock_wheels.py key"), fetch.index("lock_wheels.py fetch")
        )
        self.assertLess(
            fetch.index("lock_wheels.py fetch"), fetch.index("name: e2e-lock-wheels\n")
        )
        self.assertIn("key: ${{ steps.lock-wheels.outputs.key }}", fetch)
        # Beside changes, not after it: only the runner pool choice comes first.
        self.assertIn("\n    needs: queue-pool\n", fetch)
        self.assertEqual(fetch.count("\n    needs:"), 1)
        shard = self.e2e["e2e"]
        # queue-forks: the cache login's fork answer, not the wheels' path.
        # e2e-images: built with the same wheels (its backend entry places them);
        # e2e-images-frontend: the single shared frontend this leg runs.
        self.assertIn(
            "needs: [changes, lock-wheels, queue-forks, e2e-images, e2e-images-frontend]",
            " ".join(shard.split()).replace("[ ", "[").replace(", ]", "]"),
        )
        # Required only when the plan has a Distributed stack.
        self.assertIn("needs.lock-wheels.result == 'success'", shard)
        self.assertIn(
            "!contains(fromJSON(needs.changes.outputs.stacks), 'distributed')", shard
        )
        self.assertIn(
            "if: env.BUILD_BACKEND == 'true' && matrix.stack == 'distributed'", shard
        )
        self.assertNotIn("\n    permissions:", fetch)  # the workflow's read only
        place = shard.index("name: e2e-lock-wheels\n")
        self.assertIn("path: futureagi/docker/lock-wheels\n", shard[place:])
        self.assertLess(place, shard.index("name: Build the stack images from PR code"))

    def test_the_cache_writer_places_the_same_wheel_before_building(self):
        steps = self.cache.split("\n    steps:\n", 1)[1]
        self.assertLess(
            steps.index("lock_wheels.py key"), steps.index("lock_wheels.py fetch")
        )
        self.assertIn("futureagi/docker/lock-wheels/", steps)
        self.assertLess(
            steps.index("lock_wheels.py fetch"),
            steps.index("uses: docker/build-push-action"),
        )
        # The standard build only: slim installs no extras.
        self.assertEqual(steps.count("if: matrix.tag == 'backend'"), 3)
        self.assertNotIn("matrix.context == 'futureagi'", steps)

    def test_e2e_lock_wheel_actions_are_pinned_by_sha(self):
        refs = re.findall(
            r"uses: actions/(?:cache|upload-artifact)@(\S+)", self.e2e["lock-wheels"]
        )
        refs += re.findall(r"uses: actions/cache@(\S+)", self.cache)
        # The shard's download step is the one that names this artifact.
        place = self.e2e["e2e"].split("name: e2e-lock-wheels\n", 1)[0]
        refs.append(re.findall(r"uses: actions/download-artifact@(\S+)", place)[-1])
        self.assertEqual(len(refs), 4)
        for ref in refs:
            self.assertRegex(ref, r"^[0-9a-f]{40}$")


BUILT_NAME = "hdbscan"
SDIST = b"synthetic sdist bytes\n"
SDIST_DIGEST = hashlib.sha256(SDIST).hexdigest()
SDIST_URL = "https://files.pythonhosted.org/packages/0c/22/hdbscan-0.8.41.tar.gz"


def built_lock_text(*, url=SDIST_URL, digest="sha256:" + SDIST_DIGEST, source=REGISTRY):
    sdist = f'{{ url = "{url}", hash = "{digest}" }}'
    entry = package(BUILT_NAME, "0.8.41", source) + f"sdist = {sdist}\n"
    return lock_text() + entry


def wheel_bytes(name=BUILT_NAME, version="0.8.41"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as wheel:
        metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nbody\n"
        # A ZipInfo carries a fixed 1980-01-01 timestamp, so two calls always
        # produce the same bytes (writestr(name, ...) would store the clock).
        wheel.writestr(zipfile.ZipInfo("hdbscan-0.8.41.dist-info/METADATA"), metadata)
    return stream.getvalue()


class Builder:
    """Stands in for pip: writes `body` under `name` and records each call."""

    def __init__(self, body=None, name=None, error=None):
        self.body, self.name, self.error, self.calls = body, name, error, []

    def __call__(self, sdist, out):
        self.calls.append(sdist.read_bytes())
        if self.error:
            raise self.error
        out.mkdir(parents=True)
        name = self.name or f"hdbscan-0.8.41-{lock_wheels.wheel_tag()}.whl"
        (out / name).write_bytes(self.body if self.body is not None else wheel_bytes())


class BuiltTest(unittest.TestCase):
    """hdbscan has no wheel for the runners: the plan job builds it once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.cache, self.out = self.dir / "cache", self.dir / "out"
        self.items = [lock_wheels.built(built_lock_text(), BUILT_NAME)]
        self.wheel = f"hdbscan-0.8.41-{lock_wheels.wheel_tag()}.whl"

    def build(self, builder, opener=None):
        lock_wheels.build(
            self.items,
            self.cache,
            self.out,
            builder=builder,
            opener=opener or Opener(SDIST),
            sleep=lambda _: None,
            clock=lambda: 0.0,
        )

    def test_the_lock_pins_a_pypi_sdist_by_hash(self):
        (item,) = self.items
        self.assertEqual((item.url, item.sha256), (SDIST_URL, SDIST_DIGEST))
        self.assertEqual(item.filename, "hdbscan-0.8.41.tar.gz")
        for label, text in {
            "no sdist hash": built_lock_text(digest="md5:" + SDIST_DIGEST[:32]),
            "another host": built_lock_text(url=SDIST_URL.replace("files.", "evil.")),
            "another file": built_lock_text(url=SDIST_URL.replace("0.8.41", "0.8.40")),
            "a URL source": built_lock_text(source=f'{{ url = "{SDIST_URL}" }}'),
            "absent": lock_text(),
        }.items():
            with self.subTest(label), self.assertRaises(lock_wheels.LockError):
                lock_wheels.built(text, BUILT_NAME)

    def test_the_built_key_is_its_own_and_moves_with_the_sdist_and_interpreter(self):
        urls = [lock_wheels.locked(lock_text(), NAME)]
        plain = lock_wheels.key(urls)
        first = lock_wheels.key(urls, self.items)
        other = lock_wheels.built(
            built_lock_text(digest="sha256:" + "0" * 64), BUILT_NAME
        )
        self.assertRegex(first, r"^backend-lock-wheels-built-v1-[0-9a-f]{64}$")
        self.assertNotEqual(first, plain)
        self.assertNotEqual(first, lock_wheels.key(urls, [other]))
        real = lock_wheels.wheel_tag
        self.addCleanup(setattr, lock_wheels, "wheel_tag", real)
        lock_wheels.wheel_tag = lambda: "cp313-cp313-linux_aarch64"
        self.assertNotEqual(first, lock_wheels.key(urls, self.items))

    def test_a_cold_build_checks_the_sdist_then_stages_one_wheel(self):
        builder = Builder()
        opener = Opener(SDIST)
        self.build(builder, opener)
        self.assertEqual(opener.calls, [(SDIST_URL, lock_wheels.READ_TIMEOUT_SECONDS)])
        self.assertEqual(builder.calls, [SDIST])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [self.wheel])
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), [self.wheel])

    def test_a_warm_cache_is_used_without_network_or_build(self):
        self.cache.mkdir()
        (self.cache / self.wheel).write_bytes(wheel_bytes())
        builder, opener = Builder(), Opener(SDIST)
        self.build(builder, opener)
        self.assertEqual((opener.calls, builder.calls), ([], []))
        self.assertEqual((self.out / self.wheel).read_bytes(), wheel_bytes())

    def test_a_cache_copy_of_another_version_is_rebuilt(self):
        self.cache.mkdir()
        for body in (b"not a zip", wheel_bytes(version="0.8.40")):
            with self.subTest(body=body[:9]):
                (self.cache / self.wheel).write_bytes(body)
                builder = Builder()
                self.build(builder)
                self.assertEqual(len(builder.calls), 1)
                self.assertEqual((self.cache / self.wheel).read_bytes(), wheel_bytes())
                for path in self.out.iterdir():
                    path.unlink()

    def test_an_sdist_that_differs_from_the_lock_is_never_built(self):
        builder = Builder()
        with self.assertRaises(lock_wheels.WheelError):
            self.build(builder, Opener(b"tampered sdist"))
        self.assertEqual(builder.calls, [])
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_a_failed_or_unexpected_build_stages_nothing(self):
        for builder in (
            Builder(error=subprocess.CalledProcessError(1, "pip")),
            Builder(name="hdbscan-0.8.41-cp39-cp39-win_amd64.whl"),
            Builder(body=wheel_bytes(name="other")),
        ):
            with self.subTest(builder=builder.name or builder.error):
                with self.assertRaises(lock_wheels.WheelError):
                    self.build(builder)
                self.assertEqual(list(self.cache.iterdir()), [])
                self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_consumers_pin_the_staged_bytes_or_find_none(self):
        urls = [lock_wheels.locked(lock_text(), NAME)]
        (self.dir / urls[0].filename).write_bytes(WHEEL)
        # A run whose plan did not build: only the URL wheel.
        text = lock_wheels.requirements(urls, self.dir, self.items)
        self.assertNotIn(BUILT_NAME, text)
        body = wheel_bytes()
        (self.dir / self.wheel).write_bytes(body)
        text = lock_wheels.requirements(urls, self.dir, self.items)
        digest = hashlib.sha256(body).hexdigest()
        uri = (self.dir / self.wheel).resolve().as_uri()
        self.assertIn(f"{BUILT_NAME} @ {uri} --hash=sha256:{digest}\n", text)
        self.assertNotIn(BUILT_NAME, lock_wheels.requirements(urls, self.dir, ()))

    def test_a_staged_wheel_for_another_interpreter_or_version_fails(self):
        urls = [lock_wheels.locked(lock_text(), NAME)]
        (self.dir / urls[0].filename).write_bytes(WHEEL)
        for name, body in (
            ("hdbscan-0.8.41-cp39-cp39-win_amd64.whl", wheel_bytes()),
            (self.wheel, wheel_bytes(version="0.8.40")),
        ):
            with self.subTest(name=name):
                for path in self.dir.glob("hdbscan-*"):
                    path.unlink()
                (self.dir / name).write_bytes(body)
                with self.assertRaises(lock_wheels.WheelError):
                    lock_wheels.requirements(urls, self.dir, self.items)

    def test_the_installed_package_must_import_at_the_locked_version(self):
        python = self.dir / "python"
        cases = (
            ("echo 0.8.41", False, None),
            ("echo 0.8.41", True, None),
            ("exit 0", False, None),  # not part of this job's sync
            ("exit 0", True, lock_wheels.WheelError),  # skipped, never installed
            ("echo 0.8.40", False, lock_wheels.WheelError),
            ("echo ImportError >&2; exit 1", False, lock_wheels.WheelError),
        )
        for body, required, error in cases:
            with self.subTest(body=body, required=required):
                python.write_text(f"#!/bin/sh\n{body}\n")
                python.chmod(0o755)
                if error is None:
                    lock_wheels.check_built(self.items, str(python), required=required)
                else:
                    with self.assertRaises(error):
                        lock_wheels.check_built(
                            self.items, str(python), required=required
                        )

    def test_a_package_setup_sh_skipped_is_required_without_the_flag(self):
        # The GCE shard workflow calls `check` with no flag after setup.sh.
        python = self.dir / "venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexit 0\n")  # hdbscan absent
        python.chmod(0o755)
        lock_wheels.check_built(self.items, str(python), required=False)
        (self.dir / "venv" / lock_wheels.SKIPPED_MARKER).write_text("hdbscan\n")
        with self.assertRaises(lock_wheels.WheelError):
            lock_wheels.check_built(self.items, str(python), required=False)

    def test_a_built_package_gone_from_the_lock_is_no_longer_checked(self):
        lock = self.dir / "uv.lock"
        lock.write_text(lock_text())
        self.assertEqual(lock_wheels.built_all(lock), [])
        lock.write_text(built_lock_text())
        self.assertEqual([i.name for i in lock_wheels.built_all(lock)], [BUILT_NAME])

    def test_the_gce_shard_calls_install_the_built_wheel_unchanged(self):
        # ci-runner-workflows backend-shards.yml inlines these exact calls
        # after the candidate's setup.sh, which skips hdbscan.
        lock = self.dir / "uv.lock"
        lock.write_text(built_lock_text())
        urls = lock_wheels.locked_all(lock)
        staged = self.dir / "lock-wheels"
        staged.mkdir()
        (staged / urls[0].filename).write_bytes(WHEEL)
        (staged / self.wheel).write_bytes(wheel_bytes())
        req = self.dir / "lock-wheels.txt"
        self.assertEqual(
            lock_wheels.main(["requirements", str(lock), str(staged), str(req)]), 0
        )
        lines = req.read_text().splitlines()
        self.assertEqual([line.split(" @ ")[0] for line in lines], [NAME, BUILT_NAME])
        python = self.dir / "python"
        python.write_text(
            '#!/bin/sh\ncase "$4" in hdbscan) echo 0.8.41 ;; *) echo 3.8.0 ;; esac\n'
        )
        python.chmod(0o755)
        self.assertEqual(lock_wheels.main(["check", str(lock), str(python)]), 0)

    def test_the_real_lock_has_no_runner_wheel_for_a_built_package(self):
        # Fails once hdbscan ships a manylinux wheel: then drop it from BUILT,
        # and from the --no-install-package lists.
        text = (ROOT / "futureagi/uv.lock").read_text()
        lock = tomllib.loads(text)
        for name in lock_wheels.BUILT:
            with self.subTest(name):
                item = lock_wheels.built(text, name)
                (entry,) = [p for p in lock["package"] if p["name"] == name]
                tags = [w["url"].rsplit("/", 1)[1] for w in entry.get("wheels", [])]
                linux = [t for t in tags if "linux" in t and "x86_64" in t]
                self.assertEqual(linux, [], f"{item.name} now has a Linux wheel")


class SavedArtifactFallbackTest(unittest.TestCase):
    REPO = "future-agi/future-agi"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.lock = self.dir / "uv.lock"
        self.lock.write_text(built_lock_text())
        self.items = lock_wheels.locked_all(self.lock)
        self.built_items = lock_wheels.built_all(self.lock)
        self.key = lock_wheels.key(self.items, self.built_items)
        self.built_wheel = lock_wheels.wheel_name(self.built_items[0])

    def _zip_bytes(self, files: dict[str, bytes]) -> tuple[bytes, str]:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        raw = buf.getvalue()
        return raw, "sha256:" + hashlib.sha256(raw).hexdigest()

    def _trusted_payloads(
        self,
        raw: bytes,
        digest: str,
        *,
        run_overrides=None,
        job_overrides=None,
        artifact_overrides=None,
    ):
        artifact = {
            "id": 77,
            "name": self.key,
            "expired": False,
            "size_in_bytes": len(raw),
            "digest": digest,
            "created_at": "2026-12-09T10:02:00Z",
            "workflow_run": {
                "id": 9001,
                "repository_id": 123,
                "head_repository_id": 123,
                "head_branch": "dev",
            },
            **(artifact_overrides or {}),
        }
        run = {
            "id": 9001,
            "event": "push",
            "head_branch": "dev",
            "path": lock_wheels.WORKFLOW,
            "repository": {"full_name": self.REPO},
            "head_repository": {"full_name": self.REPO},
            **(run_overrides or {}),
        }
        job = {
            "id": 501,
            "run_id": 9001,
            "name": lock_wheels.PRODUCER_JOB,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-09T10:00:00Z",
            "completed_at": "2026-12-09T10:03:00Z",
            **(job_overrides or {}),
        }
        return artifact, run, job

    def test_restores_verified_dev_push_artifact_on_cache_miss(self):
        raw, digest = self._zip_bytes(
            {
                self.items[0].filename: WHEEL,
                self.built_wheel: wheel_bytes(),
            }
        )
        artifact, run, job = self._trusted_payloads(raw, digest)
        root = f"repos/{self.REPO}/actions"
        routes = {
            f"{root}/artifacts?name={self.key}&per_page=100": json.dumps(
                {"artifacts": [artifact]}
            ).encode(),
            f"{root}/runs/9001": json.dumps(run).encode(),
            f"{root}/runs/9001/jobs?filter=latest&per_page=100&page=1": json.dumps(
                {"total_count": 1, "jobs": [job]}
            ).encode(),
            f"{root}/artifacts/77/zip": raw,
        }
        cache = self.dir / "cache"
        calls: list[str] = []

        def fake_api(endpoint: str) -> bytes:
            calls.append(endpoint)
            return routes[endpoint]

        restored = lock_wheels.restore_saved_artifact(
            self.key,
            self.items,
            self.built_items,
            cache,
            api=fake_api,
            environ={"GITHUB_REPOSITORY": self.REPO, "GH_TOKEN": "tok"},
        )
        self.assertEqual(
            sorted(restored), sorted([self.items[0].filename, self.built_wheel])
        )
        self.assertEqual((cache / self.items[0].filename).read_bytes(), WHEEL)
        self.assertTrue(
            lock_wheels.built_ok(cache / self.built_wheel, self.built_items[0])
        )
        self.assertEqual(len(calls), 4)

        # Second call sees complete cache and makes ZERO API calls.
        calls.clear()
        self.assertEqual(
            lock_wheels.restore_saved_artifact(
                self.key,
                self.items,
                self.built_items,
                cache,
                api=fake_api,
                environ={"GITHUB_REPOSITORY": self.REPO, "GH_TOKEN": "tok"},
            ),
            [],
        )
        self.assertEqual(calls, [])

    def test_rejects_untrusted_runs_and_tampered_archives(self):
        raw, digest = self._zip_bytes(
            {
                self.items[0].filename: WHEEL,
                self.built_wheel: wheel_bytes(),
            }
        )
        base_art, base_run, base_job = self._trusted_payloads(raw, digest)
        self.assertTrue(
            lock_wheels.trusted_artifact_run(base_run, self.REPO, [base_job], base_art)
        )
        untrusted = [
            ("pull_request event", {"event": "pull_request"}, {}, {}),
            ("non-dev branch", {"head_branch": "feature"}, {}, {}),
            ("wrong workflow", {"path": ".github/workflows/other.yml"}, {}, {}),
            (
                "fork head_repository",
                {"head_repository": {"full_name": "fork/future-agi"}},
                {},
                {},
            ),
            ("failed plan job", {}, {"conclusion": "failure"}, {}),
            (
                "created before job start",
                {},
                {},
                {"created_at": "2026-12-09T09:59:59Z"},
            ),
            ("created after job end", {}, {}, {"created_at": "2026-12-09T10:03:01Z"}),
        ]
        for label, r_over, j_over, a_over in untrusted:
            with self.subTest(case=label):
                art, run, job = self._trusted_payloads(
                    raw,
                    digest,
                    run_overrides=r_over,
                    job_overrides=j_over,
                    artifact_overrides=a_over,
                )
                self.assertFalse(
                    lock_wheels.trusted_artifact_run(run, self.REPO, [job], art)
                )

        # Tampered zip digest, wrong wheel hash, traversal name, or wrong built wheel all raise.
        with self.assertRaises(lock_wheels.WheelError):
            lock_wheels.unpack_saved_artifact(
                raw, "sha256:" + "0" * 64, self.items, self.built_items, self.dir / "c1"
            )
        bad_wheel_raw, bad_wheel_digest = self._zip_bytes(
            {self.items[0].filename: b"tampered", self.built_wheel: wheel_bytes()}
        )
        with self.assertRaises(lock_wheels.WheelError):
            lock_wheels.unpack_saved_artifact(
                bad_wheel_raw,
                bad_wheel_digest,
                self.items,
                self.built_items,
                self.dir / "c2",
            )
        traversal_raw, traversal_digest = self._zip_bytes(
            {"../evil.whl": WHEEL, self.built_wheel: wheel_bytes()}
        )
        with self.assertRaises(lock_wheels.WheelError):
            lock_wheels.unpack_saved_artifact(
                traversal_raw,
                traversal_digest,
                self.items,
                self.built_items,
                self.dir / "c3",
            )

    def test_api_errors_fail_open_without_failing_plan(self):
        cache = self.dir / "cache"

        def boom(_endpoint: str) -> bytes:
            raise subprocess.CalledProcessError(1, "gh api")

        self.assertEqual(
            lock_wheels.restore_saved_artifact(
                self.key,
                self.items,
                self.built_items,
                cache,
                api=boom,
                environ={"GITHUB_REPOSITORY": self.REPO, "GH_TOKEN": "tok"},
            ),
            [],
        )

    def test_plan_workflow_uses_readonly_merge_group_cache_and_dev_push_upload(self):
        plan = jobs((ROOT / ".github/workflows/backend-ci.yml").read_text())["plan"]
        self.assertIn("actions/cache/restore@", plan)
        self.assertIn("github.event_name == 'merge_group'", plan)
        self.assertIn("name: ${{ steps.lock-wheels.outputs.key }}", plan)
        self.assertIn("GH_TOKEN: ${{ github.token }}", plan)


class TorchCudaSkipTest(unittest.TestCase):
    """Non-agentic_eval backend jobs skip the ~2.6 GiB Torch/CUDA wheel stack
    and preserve an unpruned no-torch uv wheel cache."""

    def test_synthetic_lock_filter_selects_only_torch_and_cuda_packages(self):
        synthetic = (
            "version = 1\n"
            + package("django", "5.1.0", REGISTRY)
            + package("torch", "2.11.0", REGISTRY)
            + package("torchvision", "0.26.0", REGISTRY)
            + package("torchmetrics", "1.9.0", REGISTRY)
            + package("torch-fidelity", "0.4.0", REGISTRY)
            + package("triton", "3.6.0", REGISTRY)
            + package("nvidia-cublas", "13.0.0", REGISTRY)
            + package("nvidia-cudnn-cu13", "9.0.0", REGISTRY)
            + package("cuda-bindings", "13.0.0", REGISTRY)
            + package("cuda-toolkit", "13.0.0", REGISTRY)
            + package("scipy", "1.14.0", REGISTRY)
            + package("pytorch-unrelated", "1.0.0", REGISTRY)
        )
        self.assertEqual(
            lock_wheels.torch_cuda_packages(synthetic),
            [
                "cuda-bindings",
                "cuda-toolkit",
                "nvidia-cublas",
                "nvidia-cudnn-cu13",
                "torch",
                "torch-fidelity",
                "torchmetrics",
                "torchvision",
                "triton",
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = pathlib.Path(tmp) / "uv.lock"
            lock_path.write_text(synthetic)
            result = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "skip-torch-cuda", str(lock_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(),
                lock_wheels.torch_cuda_packages(synthetic),
            )
            lock_path.write_text("[[package]\n")
            self.assertEqual(lock_wheels.main(["skip-torch-cuda", str(lock_path)]), 1)

    def test_real_lock_torch_cuda_skip_set_has_no_external_non_ml_reverse_deps(self):
        lock_path = ROOT / "futureagi/uv.lock"
        lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        skipped = lock_wheels.torch_cuda_all(lock_path)
        skipped_set = set(skipped)
        self.assertTrue(lock_wheels.TORCH_CUDA_EXACT <= skipped_set)
        self.assertTrue(any(name.startswith("nvidia-") for name in skipped))
        self.assertTrue(any(name.startswith("cuda-") for name in skipped))
        for name in skipped:
            self.assertTrue(
                name in lock_wheels.TORCH_CUDA_EXACT
                or name.startswith(lock_wheels.TORCH_CUDA_PREFIXES),
                f"unexpected package in skip set: {name}",
            )
        all_names = {pkg["name"] for pkg in lock["package"]}
        for name in all_names - skipped_set:
            self.assertNotIn(name, lock_wheels.TORCH_CUDA_EXACT)
            self.assertFalse(
                name.startswith(lock_wheels.TORCH_CUDA_PREFIXES),
                f"missed Torch/CUDA package: {name}",
            )
        # Fail if any package outside the skip set depends on a skipped package,
        # except core-backend's own optional `ml` extra.
        unexpected_rdeps = []
        for pkg in lock["package"]:
            pname = pkg["name"]
            if pname in skipped_set:
                continue
            for dep in pkg.get("dependencies", []):
                if dep["name"] in skipped_set:
                    unexpected_rdeps.append((pname, "dependencies", dep["name"]))
            for group, deps in (pkg.get("optional-dependencies") or {}).items():
                if pname == "core-backend" and group == "ml":
                    continue
                for dep in deps:
                    if dep["name"] in skipped_set:
                        unexpected_rdeps.append(
                            (pname, f"optional[{group}]", dep["name"])
                        )
            for group, deps in (pkg.get("dev-dependencies") or {}).items():
                for dep in deps:
                    if dep["name"] in skipped_set:
                        unexpected_rdeps.append((pname, f"dev[{group}]", dep["name"]))
        self.assertEqual(unexpected_rdeps, [])

    def test_setup_sh_skips_torch_cuda_unless_include_torch_is_true(self):
        script = ROOT / ".github/actions/backend-test-packages/environment/setup.sh"
        synthetic = (
            "version = 1\n"
            + package("django", "5.1.0", REGISTRY)
            + package("torch", "2.11.0", REGISTRY)
            + package("nvidia-cublas", "13.0.0", REGISTRY)
            + package("cuda-toolkit", "13.0.0", REGISTRY)
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name, body in {
                "uv": 'echo "$*" >> "$RUNNER_TEMP/syncs"; mkdir -p .venv',
                "docker": "exit 0",
            }.items():
                tool = root / name
                tool.write_text("#!/bin/sh\n" + body + "\n")
                tool.chmod(0o755)
            work = root / "futureagi"
            work.mkdir()
            (work / "uv.lock").write_text(synthetic)
            base_env = {
                "PATH": f"{root}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(root),
                "PROFILE": "tuned",
            }
            for include_torch, expected_tail in (
                (None, ""),
                (
                    "false",
                    " --no-install-package cuda-toolkit"
                    " --no-install-package nvidia-cublas"
                    " --no-install-package torch",
                ),
                ("true", ""),
            ):
                with self.subTest(include_torch=include_torch):
                    (root / "syncs").unlink(missing_ok=True)
                    env = dict(base_env)
                    if include_torch is not None:
                        env["INCLUDE_TORCH"] = include_torch
                    subprocess.run(
                        ["bash", str(script)],
                        env=env,
                        cwd=work,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    (sync,) = (root / "syncs").read_text().splitlines()
                    self.assertEqual(
                        sync,
                        "sync --frozen --all-extras"
                        " --no-install-package en-core-web-sm"
                        " --no-install-package hdbscan"
                        " --no-compile-bytecode --link-mode hardlink" + expected_tail,
                    )

    def test_workflow_and_action_wire_include_torch_prune_cache_and_cache_suffix(self):
        env_action = (
            ROOT / ".github/actions/backend-test-packages/environment/action.yml"
        ).read_text()
        self.assertIn("include-torch:", env_action)
        self.assertIn("prune-cache: ${{ inputs.include-torch == 'true' }}", env_action)
        self.assertIn(
            "cache-suffix: ${{ inputs.include-torch == 'true' && 'full-v2' || 'no-torch-v2' }}",
            env_action,
        )
        self.assertIn("INCLUDE_TORCH: ${{ inputs.include-torch }}", env_action)
        # Default for include-torch is "false".
        include_block = env_action.split("\n  include-torch:\n", 1)[1]
        self.assertIn('default: "false"', include_block)

        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        all_jobs = jobs(workflow)
        # Only the shard job passes include-torch, and only for agentic_eval.
        self.assertIn(
            "include-torch: ${{ matrix.suite == 'agentic_eval' && 'true' || 'false' }}",
            all_jobs["test"],
        )
        for name, job in all_jobs.items():
            if name != "test":
                self.assertNotIn(
                    "include-torch:", job, f"{name} must inherit default false"
                )
        db_action = (
            ROOT / ".github/actions/backend-test-packages/database/action.yml"
        ).read_text()
        self.assertNotIn("include-torch:", db_action)

        # saml-multiworker preserves the no-torch wheel cache and skips Torch/CUDA.
        saml = all_jobs["saml-multiworker"]
        self.assertIn("prune-cache: false", saml)
        self.assertIn("cache-suffix: no-torch-v2", saml)
        self.assertIn("lock_wheels.py skip-torch-cuda uv.lock", saml)
        self.assertIn('--no-install-package "$pkg"', saml)


class WheelBytesTest(unittest.TestCase):
    def test_two_calls_give_the_same_bytes_whatever_the_clock_says(self):
        # A zip stores time in 2-second steps; a clock that moves a step between
        # two calls must not change the bytes.
        ticks = itertools.count(1_800_000_000.0, 2.1)
        with mock.patch("time.time", side_effect=lambda: next(ticks)):
            first, second = wheel_bytes(), wheel_bytes()
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
