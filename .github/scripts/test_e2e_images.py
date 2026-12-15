"""Tests for e2e_images.py.

The script runs as a subprocess against a fake `docker` and a fake checkout
HEAD on PATH (real `zstd`). The fake docker keeps its image store in a JSON
file: `bake --print` answers with the plan the test sets, a bake "builds"
each target as an image whose ID the test chooses, and save/load move that
ID through the archive. A donated artifact is copied where the leg's
download-artifact step would put it.
"""

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
SCRIPT = SCRIPTS / "e2e_images.py"
sys.path.insert(0, str(SCRIPTS))

import e2e_images  # noqa: E402

SHA = "a" * 40
RUN = "4242"
BACKEND = {
    "context": "futureagi",
    "dockerfile": "Dockerfile.oss",
    "tags": ["futureagi/future-agi:e2e-ci"],
    "cache-from": [{"type": "registry", "ref": "ghcr.io/x/e2e-cache:backend"}],
    "output": [{"type": "docker"}],
}
FRONTEND = {
    "context": "frontend",
    "dockerfile": "Dockerfile",
    "tags": ["futureagi/frontend:e2e-ci"],
    "output": [{"type": "docker"}],
}
CODE_EXECUTOR_BASE = {
    "context": "futureagi/code-executor",
    "dockerfile": "Dockerfile.base",
    "cache-from": [
        {"type": "registry", "ref": "ghcr.io/x/e2e-cache:code-executor-base"}
    ],
    "output": [{"type": "cacheonly"}],
}
CODE_EXECUTOR = {
    "context": "futureagi/code-executor",
    "dockerfile": "Dockerfile",
    "contexts": {"code-executor-base": "target:code-executor-base"},
    "args": {"CODE_EXECUTOR_BASE": "code-executor-base"},
    "tags": ["futureagi/code-executor:e2e-ci"],
    "cache-from": [{"type": "registry", "ref": "ghcr.io/x/e2e-cache:code-executor"}],
    "output": [{"type": "docker"}],
}

FAKE_DOCKER = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import fcntl, json, os, sys, time
    state_path = os.environ["FAKE_STATE"]
    lock_file = open(state_path + ".lock", "a+")
    args = sys.argv[1:]
    if args[0] == "load" and os.environ.get("FAKE_LOAD_DELAY"):
        delay = float(os.environ["FAKE_LOAD_DELAY"])
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        state = json.load(open(state_path))
        state["active_loads"] = state.get("active_loads", 0) + 1
        state["max_active_loads"] = max(state.get("max_active_loads", 0), state["active_loads"])
        json.dump(state, open(state_path, "w"))
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        time.sleep(delay)
    fcntl.flock(lock_file, fcntl.LOCK_EX)
    state = json.load(open(state_path))
    def done():
        json.dump(state, open(state_path, "w"))
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        sys.exit(0)
    if args[:2] == ["buildx", "bake"]:
        rest = [a for a in args[2:] if a not in ("-f", "e2e/stack/docker-bake.hcl")]
        plan = json.load(open(os.environ["FAKE_PLAN"]))
        if "--print" in rest:
            print(json.dumps({"target": plan}))
            done()
        state["bakes"].append(rest)
        for target, definition in plan.items():
            if definition.get("tags"):
                state["images"][definition["tags"][0]] = os.environ["FAKE_BUILD_ID"]
        done()
    if args[0] == "save":
        sys.stdout.write(json.dumps({"ref": args[1], "id": state["images"][args[1]]}))
        done()
    if args[0] == "load":
        if os.environ.get("FAKE_LOAD_DELAY"):
            state["active_loads"] = max(0, state.get("active_loads", 1) - 1)
        saved = json.loads(sys.stdin.read())
        state["images"][saved["ref"]] = os.environ.get("FAKE_LOAD_ID") or saved["id"]
        state.setdefault("loads", []).append(saved["ref"])
        print("Loaded image: " + saved["ref"])
        done()
    if args[:2] == ["image", "inspect"]:
        ref = args[-1]
        if ref.startswith("sha256:") and ref in state["images"].values():
            print(ref)
            done()
        if ref not in state["images"]:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            sys.exit(1)
        print(state["images"][ref])
        done()
    if args[0] == "tag":
        state["images"][args[2]] = args[1]
        state["tags"].append(args[1:])
        done()
    fcntl.flock(lock_file, fcntl.LOCK_UN)
    sys.exit("fake docker: unexpected " + " ".join(args))
    """
)

FAKE_GIT = '#!/bin/sh\necho "$FAKE_HEAD"\n'


class Harness(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("git", FAKE_GIT)):
            tool = bin_dir / name
            tool.write_text(body)
            tool.chmod(0o755)
        self.state = self.root / "state.json"
        self.state.write_text(json.dumps({"images": {}, "bakes": [], "tags": []}))
        self.plan_file = self.root / "plan.json"
        (self.root / "temp").mkdir()
        # Where the leg's download-artifact step puts the run's artifacts.
        self.artifacts = self.root / "temp" / "e2e-images"
        self.artifacts.mkdir()
        zstd = pathlib.Path(shutil.which("zstd")).parent
        self.env = {
            "PATH": f"{bin_dir}:{zstd}:/usr/bin:/bin",
            "FAKE_STATE": str(self.state),
            "FAKE_PLAN": str(self.plan_file),
            "FAKE_HEAD": SHA,
            "FAKE_BUILD_ID": "sha256:" + "1" * 64,
            "GITHUB_SHA": SHA,
            "GITHUB_RUN_ID": RUN,
            "GITHUB_REPOSITORY": "future-agi/future-agi",
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_OUTPUT": str(self.root / "output"),
            "RUNNER_TEMP": str(self.root / "temp"),
            "E2E_IMAGES": "success",
        }

    def run_script(self, *args, plan, **env):
        self.plan_file.write_text(json.dumps(plan))
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def store(self):
        return json.loads(self.state.read_text())

    def donate(self, target, definition, extra_plan=None, **env):
        """Run `save` for one target and publish its artifact to the fake gh."""
        out = self.root / "donor"
        plan = {target: definition, **(extra_plan or {})}
        done = self.run_script("save", str(out), target, plan=plan, **env)
        self.assertEqual(done.returncode, 0, done.stderr)
        outputs = dict(
            line.split("=", 1)
            for line in pathlib.Path(self.env["GITHUB_OUTPUT"]).read_text().splitlines()
        )
        shutil.copytree(outputs["path"], self.artifacts / outputs["name"])
        shutil.rmtree(out)
        return outputs["name"]

    def fresh_leg(self):
        """A leg's own docker store: nothing built, nothing loaded."""
        self.state.write_text(json.dumps({"images": {}, "bakes": [], "tags": []}))


class ArtifactName(unittest.TestCase):
    def test_ignores_where_the_image_goes_but_not_how_it_is_built(self):
        base = e2e_images.artifact_name("frontend", FRONTEND)
        moved = {
            **FRONTEND,
            "tags": ["futureagi/frontend:9.9.9"],
            "cache-from": [],
            "output": [{"type": "cacheonly"}],
        }
        self.assertEqual(e2e_images.artifact_name("frontend", moved), base)
        rebuilt = {**FRONTEND, "args": {"VITE_HOST_API": "http://localhost:28113"}}
        self.assertNotEqual(e2e_images.artifact_name("frontend", rebuilt), base)
        self.assertNotEqual(e2e_images.artifact_name("gateway", FRONTEND), base)
        self.assertRegex(base, r"^e2e-image-frontend-[0-9a-f]{16}$")

    def test_backend_artifact_names_distinguish_standard_and_slim_variants(self):
        standard = e2e_images.artifact_name("backend", BACKEND)
        slim = e2e_images.artifact_name(
            "backend", {**BACKEND, "args": {"IMAGE_VARIANT": "slim"}}
        )
        self.assertRegex(standard, r"^e2e-image-backend-standard-[0-9a-f]{16}$")
        self.assertRegex(slim, r"^e2e-image-backend-slim-[0-9a-f]{16}$")
        self.assertNotEqual(standard, slim)


class SaveAndLoad(Harness):
    def test_a_leg_loads_and_tags_what_the_donor_built(self):
        self.donate("backend", BACKEND)
        self.donate("frontend", FRONTEND)
        # An image this leg does not run, downloaded with the rest.
        self.donate("backend", {**BACKEND, "args": {"IMAGE_VARIANT": "slim"}})
        self.fresh_leg()
        # A Standalone leg tags the same images with its own version.
        leg = {
            "backend": {**BACKEND, "tags": ["futureagi/future-agi:1.2.3"]},
            "frontend": {**FRONTEND, "tags": ["futureagi/frontend:1.2.3"]},
        }
        done = self.run_script("load", "backend", "frontend", plan=leg)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        store = self.store()
        built = self.env["FAKE_BUILD_ID"]
        self.assertEqual(store["images"]["futureagi/future-agi:1.2.3"], built)
        self.assertEqual(store["images"]["futureagi/frontend:1.2.3"], built)
        self.assertEqual(store["bakes"], [])
        self.assertIn(
            f"Using the 2 images the E2E images job built from {SHA} in this run.",
            done.stdout,
        )
        # The downloaded archives are deleted, used or not.
        self.assertFalse(self.artifacts.exists())

    def test_save_records_the_run_the_commit_and_the_image_id(self):
        name = self.donate("backend", BACKEND)
        manifest = json.loads((self.artifacts / name / "manifest.json").read_text())
        self.assertEqual(
            manifest,
            {
                "run_id": RUN,
                "sha": SHA,
                "target": "backend",
                "artifact": name,
                "ref": "futureagi/future-agi:e2e-ci",
                "id": self.env["FAKE_BUILD_ID"],
            },
        )

    def test_save_refuses_a_checkout_that_is_not_the_runs_commit(self):
        done = self.run_script(
            "save",
            str(self.root / "donor"),
            "backend",
            plan={"backend": BACKEND},
            FAKE_HEAD="b" * 40,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.store()["bakes"], [])

    def test_load_runs_with_bounded_two_way_parallelism(self):
        gateway = {
            "context": "agentcc-gateway",
            "dockerfile": "Dockerfile",
            "tags": ["futureagi/agentcc-gateway:e2e-ci"],
            "output": [{"type": "docker"}],
        }
        self.donate("backend", BACKEND, FAKE_BUILD_ID="sha256:" + "1" * 64)
        self.donate("frontend", FRONTEND, FAKE_BUILD_ID="sha256:" + "2" * 64)
        self.donate("gateway", gateway, FAKE_BUILD_ID="sha256:" + "3" * 64)
        self.fresh_leg()
        done = self.run_script(
            "load",
            "backend",
            "frontend",
            "gateway",
            plan={"backend": BACKEND, "frontend": FRONTEND, "gateway": gateway},
            FAKE_LOAD_DELAY="0.2",
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        store = self.store()
        self.assertEqual(store["max_active_loads"], e2e_images.LOAD_CONCURRENCY)
        self.assertEqual(len(store["loads"]), 3)
        self.assertEqual(
            store["images"]["futureagi/future-agi:e2e-ci"], "sha256:" + "1" * 64
        )
        self.assertEqual(
            store["images"]["futureagi/frontend:e2e-ci"], "sha256:" + "2" * 64
        )
        self.assertEqual(
            store["images"]["futureagi/agentcc-gateway:e2e-ci"], "sha256:" + "3" * 64
        )

    def test_save_and_load_ignore_helper_stage_dependency_targets(self):
        self.donate("backend", BACKEND, FAKE_BUILD_ID="sha256:" + "1" * 64)
        name = self.donate(
            "code-executor",
            CODE_EXECUTOR,
            extra_plan={"code-executor-base": CODE_EXECUTOR_BASE},
            FAKE_BUILD_ID="sha256:" + "4" * 64,
        )
        manifest = json.loads((self.artifacts / name / "manifest.json").read_text())
        self.assertEqual(manifest["target"], "code-executor")
        self.assertEqual(manifest["ref"], "futureagi/code-executor:e2e-ci")
        self.fresh_leg()
        leg = {
            "backend": {**BACKEND, "tags": ["futureagi/future-agi:1.2.3"]},
            "code-executor": {
                **CODE_EXECUTOR,
                "tags": ["futureagi/code-executor:1.2.3"],
            },
            "code-executor-base": {
                **CODE_EXECUTOR_BASE,
                "cache-from": [{"type": "registry", "ref": "ghcr.io/other/cache:base"}],
            },
        }
        done = self.run_script("load", "default", plan=leg)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        store = self.store()
        self.assertEqual(
            store["images"]["futureagi/future-agi:1.2.3"], "sha256:" + "1" * 64
        )
        self.assertEqual(
            store["images"]["futureagi/code-executor:1.2.3"], "sha256:" + "4" * 64
        )
        self.assertEqual(len(store["loads"]), 2)
        self.assertIn(
            f"Using the 2 images the E2E images job built from {SHA} in this run.",
            done.stdout,
        )

    def test_helper_stage_build_change_invalidates_dependent_artifact(self):
        self.donate(
            "code-executor",
            CODE_EXECUTOR,
            extra_plan={"code-executor-base": CODE_EXECUTOR_BASE},
        )
        self.fresh_leg()
        leg = {
            "code-executor": CODE_EXECUTOR,
            "code-executor-base": {
                **CODE_EXECUTOR_BASE,
                "args": {"PYTHON_VERSION": "3.13"},
            },
        }
        done = self.run_script("load", "code-executor", plan=leg)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("no artifact e2e-image-code-executor-", done.stdout)
        self.assertEqual(self.store()["images"], {})

    def test_save_refuses_non_exported_helper_target(self):
        done = self.run_script(
            "save",
            str(self.root / "donor"),
            "code-executor-base",
            plan={"code-executor-base": CODE_EXECUTOR_BASE},
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("save takes one target, got []", done.stderr)
        self.assertEqual(self.store()["bakes"], [])


class Refusals(Harness):
    def assert_falls_back(self, done, reason):
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        lines = [
            line for line in done.stdout.splitlines() if line.startswith("::warning")
        ]
        self.assertEqual(len(lines), 1, done.stdout)
        self.assertIn(reason, lines[0])
        self.assertTrue(lines[0].endswith("this leg builds its own."), lines[0])
        self.assertFalse(self.artifacts.exists())

    def test_a_leg_built_with_other_args_finds_no_image(self):
        self.donate("frontend", FRONTEND)
        self.fresh_leg()
        custom = {**FRONTEND, "args": {"VITE_HOST_API": "http://localhost:28113"}}
        done = self.run_script("load", "frontend", plan={"frontend": custom})
        self.assert_falls_back(done, "no artifact e2e-image-frontend-")
        self.assertEqual(self.store()["images"], {})

    def test_one_missing_image_falls_back_for_the_leg(self):
        self.donate("backend", BACKEND)
        self.fresh_leg()
        done = self.run_script(
            "load",
            "backend",
            "frontend",
            plan={"backend": BACKEND, "frontend": FRONTEND},
        )
        self.assert_falls_back(done, "no artifact e2e-image-frontend-")
        # Manifest pre-validation refuses the leg before loading any partial set.
        self.assertEqual(self.store()["images"], {})

    def test_an_image_from_another_commit_is_refused(self):
        name = self.donate("backend", BACKEND)
        manifest = self.artifacts / name / "manifest.json"
        manifest.write_text(
            json.dumps({**json.loads(manifest.read_text()), "sha": "c" * 40})
        )
        self.fresh_leg()
        done = self.run_script("load", "backend", plan={"backend": BACKEND})
        self.assert_falls_back(done, f"was built from {'c' * 40}, not {SHA}")
        self.assertEqual(self.store()["tags"], [])

    def test_an_image_from_another_run_is_refused(self):
        name = self.donate("backend", BACKEND)
        manifest = self.artifacts / name / "manifest.json"
        manifest.write_text(
            json.dumps({**json.loads(manifest.read_text()), "run_id": "1"})
        )
        self.fresh_leg()
        done = self.run_script("load", "backend", plan={"backend": BACKEND})
        self.assert_falls_back(done, "is from run 1")

    def test_a_loaded_image_that_is_not_the_saved_one_is_refused(self):
        self.donate("backend", BACKEND)
        self.fresh_leg()
        done = self.run_script(
            "load",
            "backend",
            plan={"backend": BACKEND},
            FAKE_LOAD_ID="sha256:" + "2" * 64,
        )
        self.assert_falls_back(done, "not the saved sha256:" + "1" * 64)
        self.assertEqual(self.store()["tags"], [])

    def test_a_leg_checkout_that_is_not_the_runs_commit_is_refused(self):
        self.donate("backend", BACKEND)
        self.fresh_leg()
        done = self.run_script(
            "load", "backend", plan={"backend": BACKEND}, FAKE_HEAD="d" * 40
        )
        self.assert_falls_back(done, "is not the run's commit")
        self.assertEqual(self.store()["images"], {})

    def test_a_run_without_the_images_job_builds_without_a_warning(self):
        for result in ("skipped", ""):
            done = self.run_script(
                "load", "backend", plan={"backend": BACKEND}, E2E_IMAGES=result
            )
            self.assertEqual(done.returncode, 1)
            self.assertEqual(
                done.stdout.strip(),
                "No E2E images job in this merge_group run; this leg builds its own images.",
            )
        self.assertEqual(self.store()["images"], {})


if __name__ == "__main__":
    unittest.main()
