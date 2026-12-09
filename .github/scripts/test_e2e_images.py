"""Tests for e2e_images.py.

The script runs as a subprocess against fake `docker`, `gh` and `git` on
PATH (real `zstd`). The fake docker keeps its image store in a JSON file:
`bake --print` answers with the plan the test sets, a bake "builds" each
target as an image whose ID the test chooses, and save/load move that ID
through the archive. The fake gh serves artifacts from a directory.
"""

import json
import os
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
    "args": {"VITE_INSIGHTS_HUB": "on"},
    "tags": ["futureagi/frontend:e2e-ci"],
    "output": [{"type": "docker"}],
}

FAKE_DOCKER = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    state_path = os.environ["FAKE_STATE"]
    state = json.load(open(state_path))
    args = sys.argv[1:]
    if "GH_TOKEN" in os.environ:
        state["saw_token"] = True
    def done():
        json.dump(state, open(state_path, "w"))
        sys.exit(0)
    if args[:2] == ["buildx", "bake"]:
        rest = [a for a in args[2:] if a not in ("-f", "e2e/stack/docker-bake.hcl")]
        plan = json.load(open(os.environ["FAKE_PLAN"]))
        if "--print" in rest:
            print(json.dumps({"target": plan}))
            done()
        state["bakes"].append(rest)
        for target, definition in plan.items():
            state["images"][definition["tags"][0]] = os.environ["FAKE_BUILD_ID"]
        done()
    if args[0] == "save":
        sys.stdout.write(json.dumps({"ref": args[1], "id": state["images"][args[1]]}))
        done()
    if args[0] == "load":
        saved = json.loads(sys.stdin.read())
        state["images"][saved["ref"]] = os.environ.get("FAKE_LOAD_ID") or saved["id"]
        print("Loaded image: " + saved["ref"])
        done()
    if args[:2] == ["image", "inspect"]:
        ref = args[-1]
        if ref.startswith("sha256:") and ref in state["images"].values():
            print(ref)
            done()
        if ref not in state["images"]:
            sys.exit(1)
        print(state["images"][ref])
        done()
    if args[0] == "tag":
        state["images"][args[2]] = args[1]
        state["tags"].append(args[1:])
        done()
    sys.exit("fake docker: unexpected " + " ".join(args))
    """
)

FAKE_GH = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import os, shutil, sys
    args = sys.argv[1:]
    if os.environ.get("GH_TOKEN") != "fixture-token-not-a-secret":
        sys.exit("gh: not logged in")
    name = args[args.index("-n") + 1]
    dest = args[args.index("-D") + 1]
    with open(os.environ["FAKE_GH_LOG"], "a") as log:
        log.write(name + "\\n")
    source = os.path.join(os.environ["FAKE_ARTIFACTS"], name)
    if not os.path.isdir(source):
        sys.exit("no valid artifacts found to download")
    shutil.copytree(source, dest)
    """
)

FAKE_GIT = '#!/bin/sh\necho "$FAKE_HEAD"\n'


class Harness(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("gh", FAKE_GH), ("git", FAKE_GIT)):
            tool = bin_dir / name
            tool.write_text(body)
            tool.chmod(0o755)
        self.state = self.root / "state.json"
        self.state.write_text(json.dumps({"images": {}, "bakes": [], "tags": []}))
        self.plan_file = self.root / "plan.json"
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.gh_log = self.root / "gh.log"
        self.gh_log.touch()
        (self.root / "temp").mkdir()
        zstd = pathlib.Path(shutil.which("zstd")).parent
        self.env = {
            "PATH": f"{bin_dir}:{zstd}:/usr/bin:/bin",
            "FAKE_STATE": str(self.state),
            "FAKE_PLAN": str(self.plan_file),
            "FAKE_ARTIFACTS": str(self.artifacts),
            "FAKE_GH_LOG": str(self.gh_log),
            "FAKE_HEAD": SHA,
            "FAKE_BUILD_ID": "sha256:" + "1" * 64,
            "GITHUB_SHA": SHA,
            "GITHUB_RUN_ID": RUN,
            "GITHUB_REPOSITORY": "future-agi/future-agi",
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_OUTPUT": str(self.root / "output"),
            "RUNNER_TEMP": str(self.root / "temp"),
            "E2E_IMAGES": "success",
            "GH_TOKEN": "fixture-token-not-a-secret",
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

    def donate(self, target, definition, **env):
        """Run `save` for one target and publish its artifact to the fake gh."""
        out = self.root / "donor"
        done = self.run_script("save", str(out), target, plan={target: definition}, **env)
        self.assertEqual(done.returncode, 0, done.stderr)
        outputs = dict(line.split("=", 1) for line in pathlib.Path(self.env["GITHUB_OUTPUT"]).read_text().splitlines())
        shutil.copytree(outputs["path"], self.artifacts / outputs["name"])
        shutil.rmtree(out)
        return outputs["name"]

    def fresh_leg(self):
        """A leg's own docker store: nothing built, nothing loaded."""
        self.state.write_text(json.dumps({"images": {}, "bakes": [], "tags": []}))


class ArtifactName(unittest.TestCase):
    def test_ignores_where_the_image_goes_but_not_how_it_is_built(self):
        base = e2e_images.artifact_name("frontend", FRONTEND)
        moved = {**FRONTEND, "tags": ["futureagi/frontend:9.9.9"], "cache-from": [], "output": [{"type": "cacheonly"}]}
        self.assertEqual(e2e_images.artifact_name("frontend", moved), base)
        rebuilt = {**FRONTEND, "args": {"VITE_SKILL_TRACES": "on"}}
        self.assertNotEqual(e2e_images.artifact_name("frontend", rebuilt), base)
        self.assertNotEqual(e2e_images.artifact_name("gateway", FRONTEND), base)
        self.assertRegex(base, r"^e2e-image-frontend-[0-9a-f]{16}$")


class SaveAndLoad(Harness):
    def test_a_leg_loads_and_tags_what_the_donor_built(self):
        backend = self.donate("backend", BACKEND)
        frontend = self.donate("frontend", FRONTEND)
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
        # Only gh had the job token.
        self.assertNotIn("saw_token", store)
        self.assertEqual(sorted(self.gh_log.read_text().split()), sorted([backend, frontend]))
        self.assertIn(f"Using the 2 images the E2E images job built from {SHA} in this run.", done.stdout)
        self.assertFalse((self.root / "temp" / "e2e-images").exists())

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
        done = self.run_script("save", str(self.root / "donor"), "backend", plan={"backend": BACKEND}, FAKE_HEAD="b" * 40)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.store()["bakes"], [])


class Refusals(Harness):
    def assert_falls_back(self, done, reason):
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        lines = [line for line in done.stdout.splitlines() if line.startswith("::warning")]
        self.assertEqual(len(lines), 1, done.stdout)
        self.assertIn(reason, lines[0])
        self.assertTrue(lines[0].endswith("this leg builds its own."), lines[0])
        self.assertFalse((self.root / "temp" / "e2e-images").exists())

    def test_a_leg_built_with_other_args_finds_no_image(self):
        self.donate("frontend", FRONTEND)
        self.fresh_leg()
        skills = {**FRONTEND, "args": {"VITE_SKILL_TRACES": "on"}}
        done = self.run_script("load", "frontend", plan={"frontend": skills})
        self.assert_falls_back(done, "no artifact e2e-image-frontend-")
        self.assertEqual(self.store()["images"], {})

    def test_one_missing_image_falls_back_for_the_leg(self):
        self.donate("backend", BACKEND)
        self.fresh_leg()
        done = self.run_script("load", "backend", "frontend", plan={"backend": BACKEND, "frontend": FRONTEND})
        self.assert_falls_back(done, "no artifact e2e-image-frontend-")

    def test_an_image_from_another_commit_is_refused(self):
        name = self.donate("backend", BACKEND)
        manifest = self.artifacts / name / "manifest.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "sha": "c" * 40}))
        self.fresh_leg()
        done = self.run_script("load", "backend", plan={"backend": BACKEND})
        self.assert_falls_back(done, f"was built from {'c' * 40}, not {SHA}")
        self.assertEqual(self.store()["tags"], [])

    def test_an_image_from_another_run_is_refused(self):
        name = self.donate("backend", BACKEND)
        manifest = self.artifacts / name / "manifest.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "run_id": "1"}))
        self.fresh_leg()
        done = self.run_script("load", "backend", plan={"backend": BACKEND})
        self.assert_falls_back(done, "is from run 1")

    def test_a_loaded_image_that_is_not_the_saved_one_is_refused(self):
        self.donate("backend", BACKEND)
        self.fresh_leg()
        done = self.run_script("load", "backend", plan={"backend": BACKEND}, FAKE_LOAD_ID="sha256:" + "2" * 64)
        self.assert_falls_back(done, "not the saved sha256:" + "1" * 64)
        self.assertEqual(self.store()["tags"], [])

    def test_a_leg_checkout_that_is_not_the_runs_commit_is_refused(self):
        self.donate("backend", BACKEND)
        self.fresh_leg()
        done = self.run_script("load", "backend", plan={"backend": BACKEND}, FAKE_HEAD="d" * 40)
        self.assert_falls_back(done, "is not the run's commit")
        self.assertEqual(self.gh_log.read_text(), "")

    def test_a_run_without_the_images_job_builds_without_a_warning(self):
        for result in ("skipped", ""):
            done = self.run_script("load", "backend", plan={"backend": BACKEND}, E2E_IMAGES=result)
            self.assertEqual(done.returncode, 1)
            self.assertEqual(
                done.stdout.strip(), "No E2E images job in this merge_group run; this leg builds its own images."
            )
        self.assertEqual(self.gh_log.read_text(), "")


if __name__ == "__main__":
    unittest.main()
