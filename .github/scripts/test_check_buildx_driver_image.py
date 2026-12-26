"""Tests for check_buildx_driver_image.py and the pull-pinned-buildkit action.

The checker runs on workflow fixtures written in the shapes the workflows use
(and on shapes it must refuse), then on the repository itself. The action's
bash runs as written against a stub `docker`, `timeout` and `sleep`, so
nothing here pulls an image or waits.
"""

import io
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import check_buildx_driver_image as checker  # noqa: E402

IMAGE = f"image={checker.LOCAL_TAG}"
MIRROR = f"image=mirror.gcr.io/moby/buildkit@{checker.DIGEST}"
CHECKOUT = "      - uses: actions/checkout@v4\n"
RECLAIM = """\
      - name: Reclaim runner disk
        run: |
          sudo systemctl stop docker
          echo moved
"""
PULL = """\
      - name: Pull pinned BuildKit image (mirror, then Docker Hub)
        uses: ./.github/actions/pull-pinned-buildkit
"""

# The setup-buildx steps as they were before the pull action: the builder
# pulled its image from mirror.gcr.io itself. The checker must refuse each.
# Verbatim from git show a38fdc237:.github/workflows/e2e-ci.yml lines 694-702; re-derive with that command.
A38FDC237_E2E_CI = """\
      - uses: docker/setup-buildx-action@v3
        with:
          # BuildKit image pinned by digest on mirror.gcr.io (Google's Docker Hub cache).
          # docker.io base images try mirror.gcr.io first, then Docker Hub.
          driver-opts: |
            image=mirror.gcr.io/moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c
          buildkitd-config-inline: |
            [registry."docker.io"]
              mirrors = ["mirror.gcr.io"]
"""
# Verbatim from git show a38fdc237:.github/workflows/standalone-ci.yml lines 265-273; re-derive with that command.
A38FDC237_STANDALONE_CI = """\
      - uses: docker/setup-buildx-action@v3
        with:
          # BuildKit image pinned by digest on mirror.gcr.io (Google's Docker Hub cache).
          # No registry mirror here: the size budget reads docker.io :latest baselines
          # through this builder and must see Docker Hub's current tag.
          # The builder container reaches the registry on the runner's loopback.
          driver-opts: |
            network=host
            image=mirror.gcr.io/moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c
"""
# Verbatim from git show a38fdc237:.github/workflows/helm-ci.yml lines 344-352; re-derive with that command.
A38FDC237_HELM_CI = """\
      - uses: docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f # v3.12.0
        with:
          # BuildKit image pinned by digest on mirror.gcr.io (Google's Docker Hub cache).
          # docker.io base images try mirror.gcr.io first, then Docker Hub.
          driver-opts: |
            image=mirror.gcr.io/moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c
          buildkitd-config-inline: |
            [registry."docker.io"]
              mirrors = ["mirror.gcr.io"]
"""
# The shape that replaced them, as .github/workflows/e2e-ci.yml has it now.
PULL_THEN_SETUP_BUILDX = """\
      - name: Pull pinned BuildKit image (mirror, then Docker Hub)
        uses: ./.github/actions/pull-pinned-buildkit

      - uses: docker/setup-buildx-action@v3
        with:
          # The pinned BuildKit image, from the local tag the step above set.
          # docker.io base images try mirror.gcr.io first, then Docker Hub.
          driver-opts: |
            image=localhost/fagi-buildkit:v0.35.1
          buildkitd-config-inline: |
            [registry."docker.io"]
              mirrors = ["mirror.gcr.io"]
"""


def buildx(opts, uses="docker/setup-buildx-action@v3"):
    lines = "".join(f"            {line}\n" for line in opts)
    return f"""\
      - uses: {uses}
        with:
          # The pinned BuildKit image, from the local tag the step above set.
          driver-opts: |
{lines}          buildkitd-config-inline: |
            [registry."docker.io"]
              mirrors = ["mirror.gcr.io"]
"""


def workflow(*steps, job="build"):
    return f"on: push\njobs:\n  {job}:\n    runs-on: ubuntu-latest\n    steps:\n" + "\n".join(steps)


def composite(*steps):
    head = "name: Build\ndescription: Sets up Buildx.\nruns:\n  using: composite\n  steps:\n"
    return head + "\n".join(steps)


def check(text):
    return checker.check_text(text, "wf.yml")


def pinned_image_lines(text):
    """Lines that set image=LOCAL_TAG: in a `driver-opts: |` block, or as a
    one-line `driver-opts: image=...`."""
    count = 0
    for line in text.split("\n"):
        match = checker.KEY.match(line.strip())
        if match and checker.scalar(match["key"]).lower() == "driver-opts":
            line = checker.scalar(match["value"])
        count += line.strip() == IMAGE
    return count


def check_repo(actions, workflows=None):
    """main() on a temporary repository root with the real pull action plus
    `actions` ({directory name: action.yml text}) and `workflows` ({file name:
    workflow text}): (exit code, output)."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / ".github/workflows").mkdir(parents=True)
        for name, text in (workflows or {}).items():
            (root / ".github/workflows" / name).write_text(text, encoding="utf-8")
        actions = {"pull-pinned-buildkit": checker.ACTION_FILE.read_text(encoding="utf-8"), **actions}
        for name, text in actions.items():
            (root / ".github/actions" / name).mkdir(parents=True)
            (root / ".github/actions" / name / "action.yml").write_text(text, encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = checker.main(root)
        return code, out.getvalue()


class Checker(unittest.TestCase):
    def assertPasses(self, text, steps, images):
        self.assertEqual(check(text), ([], steps, images))

    def assertFails(self, text, *needles):
        problems = check(text)[0]
        self.assertTrue(problems, "expected a problem")
        for needle in needles:
            self.assertTrue(any(needle in p for p in problems), (needle, problems))

    def test_the_pull_then_setup_buildx_passes(self):
        self.assertPasses(workflow(CHECKOUT, RECLAIM, PULL, buildx([IMAGE])), 1, 1)

    def test_the_shapes_the_workflows_use_pass(self):
        # SHA pin with a version comment, no blank lines between steps.
        pinned = buildx([IMAGE], "docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f # v3.12.0")
        self.assertPasses(workflow(CHECKOUT, RECLAIM, PULL, pinned).replace("\n\n", "\n"), 1, 1)
        # Several driver-opts lines, as standalone-install has.
        self.assertPasses(workflow(PULL, buildx(["network=host", IMAGE])), 1, 1)
        # `- name:` first, then `uses:`, quoted.
        named = """\
      - name: Set up Buildx
        uses: "docker/setup-buildx-action@v3"
        with:
          driver-opts: |
            image=localhost/fagi-buildkit:v0.35.1
"""
        self.assertPasses(workflow(PULL, named), 1, 1)
        # Dashes at the indent of `steps:`.
        flush = workflow(PULL, buildx([IMAGE])).replace("\n      ", "\n    ")
        self.assertPasses(flush, 1, 1)

    def test_an_anchored_steps_list_is_checked_and_its_alias_adds_none(self):
        anchored = workflow(CHECKOUT, RECLAIM, PULL, buildx([MIRROR])).replace("    steps:\n", "    steps: &image_steps\n")
        self.assertFails(anchored, "driver-opts sets")
        good = workflow(CHECKOUT, RECLAIM, PULL, buildx([IMAGE])).replace("    steps:\n", "    steps: &image_steps\n")
        self.assertPasses(good + "\n  other:\n    runs-on: ubuntu-latest\n    steps: *image_steps\n", 1, 1)

    def test_setup_buildx_without_an_image_is_not_checked(self):
        endpoint = """\
      - id: buildx
        uses: docker/setup-buildx-action@v3
        with:
          endpoint: colima-fagi-update
"""
        bare = "      - uses: docker/setup-buildx-action@v3\n"
        host = """\
      - uses: docker/setup-buildx-action@v3
        with:
          # image=mirror.gcr.io/moby/buildkit:latest is a comment, not an option.
          driver-opts: network=host
"""
        self.assertPasses(workflow(CHECKOUT, endpoint, RECLAIM, bare, host), 3, 0)

    def test_a_registry_image_fails(self):
        self.assertFails(workflow(PULL, buildx([MIRROR])), "driver-opts sets image=mirror.gcr.io")
        inline = """\
      - uses: docker/setup-buildx-action@v3
        with:
          driver-opts: "image=moby/buildkit:latest"
"""
        self.assertFails(workflow(PULL, inline), "driver-opts sets image=moby/buildkit:latest")

    def test_the_pull_must_be_the_step_just_before(self):
        self.assertFails(workflow(CHECKOUT, RECLAIM, buildx([IMAGE])), "must use ./.github/actions/pull-pinned-buildkit")
        self.assertFails(workflow(PULL, RECLAIM, buildx([IMAGE])), "must use")
        self.assertFails(workflow(buildx([IMAGE]), PULL), "must use")

    def test_a_pull_in_another_job_does_not_count(self):
        text = workflow(CHECKOUT, PULL, job="first") + "  second:\n    runs-on: ubuntu-latest\n    steps:\n" + buildx([IMAGE])
        self.assertFails(text, "must use")

    def test_a_script_that_names_the_pull_is_not_the_pull(self):
        script = """\
      - name: Write an example
        run: |
          cat > example.yml <<'EOF'
          steps:
            - uses: ./.github/actions/pull-pinned-buildkit
          EOF
"""
        self.assertFails(workflow(script, buildx([IMAGE])), "must use")

    def test_the_pull_takes_its_defaults_and_always_runs(self):
        with_input = PULL + "        with:\n          digest: sha256:0000\n"
        self.assertFails(workflow(with_input, buildx([IMAGE])), "the pull step has with")
        conditional = PULL.replace("        uses:", "        if: runner.arch == 'X64'\n        uses:")
        self.assertFails(workflow(conditional, buildx([IMAGE])), "the pull step has if")

    def test_what_cannot_be_read_fails(self):
        expression = buildx(["${{ inputs.driver-opts }}"])
        self.assertFails(workflow(PULL, expression), "expression")
        folded = buildx([IMAGE]).replace("driver-opts: |", "driver-opts: >-")
        self.assertFails(workflow(PULL, folded), "folded")
        flow_with = "      - uses: docker/setup-buildx-action@v3\n        with: {driver-opts: image=moby/buildkit:latest}\n"
        self.assertFails(workflow(PULL, flow_with), "not a block mapping")
        flow_step = "      - {uses: docker/setup-buildx-action@v3, with: {driver-opts: image=moby/buildkit:latest}}\n"
        self.assertFails(workflow(PULL, flow_step), "not in block style", "1 setup-buildx references but 0")

    def test_an_anchored_driver_opts_fails(self):
        anchor = buildx([MIRROR]).replace("driver-opts: |", "driver-opts: &bk |")
        self.assertFails(workflow(PULL, anchor), "driver-opts shape could not be read")

    def test_an_aliased_driver_opts_fails(self):
        alias = "      - uses: docker/setup-buildx-action@v3\n        with:\n          driver-opts: *bk\n"
        self.assertFails(workflow(PULL, alias), "driver-opts shape could not be read")

    def test_a_plain_multi_line_driver_opts_fails(self):
        empty_first = buildx([MIRROR]).replace("driver-opts: |", "driver-opts:")
        self.assertFails(workflow(PULL, empty_first), "driver-opts shape could not be read")
        value_first = buildx([MIRROR]).replace("driver-opts: |", "driver-opts: network=host")
        self.assertFails(workflow(PULL, value_first), "driver-opts shape could not be read")

    def test_a_capitalised_action_name_is_checked(self):
        capitalised = buildx([MIRROR], "Docker/setup-buildx-action@v3")
        self.assertFails(workflow(PULL, capitalised), "driver-opts sets image=mirror.gcr.io")

    def test_a_capitalised_driver_opts_key_is_checked(self):
        # Action inputs are case-insensitive: Driver-Opts reaches setup-buildx as driver-opts.
        capitalised = buildx([MIRROR]).replace("driver-opts:", "Driver-Opts:")
        self.assertFails(workflow(PULL, capitalised), "driver-opts sets image=mirror.gcr.io")
        self.assertPasses(workflow(PULL, buildx([IMAGE]).replace("driver-opts:", "DRIVER-OPTS:")), 1, 1)

    def test_an_aliased_setup_buildx_step_is_checked_where_it_stands(self):
        pull = PULL.replace("      - name:", "      - &pull\n        name:")
        setup = buildx([IMAGE]).replace("      - uses:", "      - &buildx\n        uses:")
        second = "  second:\n    runs-on: ubuntu-latest\n    steps:\n"
        self.assertPasses(workflow(pull, setup) + second + "      - *pull\n      - *buildx\n", 1, 1)
        self.assertPasses(workflow(pull, setup) + second + "      - *pull  # the pinned pull\n" + buildx([IMAGE]), 2, 2)
        self.assertFails(workflow(pull, setup) + second + CHECKOUT + "      - *buildx\n", "must use")
        self.assertFails(workflow(pull, setup) + second + "      - *buildx\n", "must use")

    def test_an_alias_no_step_anchor_names_fails(self):
        self.assertFails(workflow(PULL, buildx([IMAGE]), "      - *buildx\n"), "names no step anchored before it")

    def test_the_repository_count_reads_both_driver_opts_forms(self):
        one_line = f"""\
      - uses: docker/setup-buildx-action@v3
        with:
          driver-opts: {IMAGE}  # the local tag
"""
        text = workflow(PULL, buildx([IMAGE]), PULL, one_line)
        self.assertEqual(check(text), ([], 2, 2))
        self.assertEqual(pinned_image_lines(text), 2)

    def test_a_composite_action_is_checked(self):
        bad = composite(buildx(["image=mirror.gcr.io/moby/buildkit@sha256:abc"]))
        code, out = check_repo({"bad": bad})
        self.assertNotEqual(code, 0, out)
        self.assertIn(".github/actions/bad/action.yml", out)
        self.assertIn("driver-opts sets image=mirror.gcr.io/moby/buildkit@sha256:abc", out)
        self.assertIn("must use ./.github/actions/pull-pinned-buildkit", out)

    def test_a_composite_action_that_pulls_first_passes(self):
        code, out = check_repo({"good": composite(PULL, buildx([IMAGE]))})
        self.assertEqual(code, 0, out)
        self.assertIn("1 set image=", out)

    def assertOldShapeFails(self, name, step):
        code, out = check_repo({}, {name: workflow(CHECKOUT, step)})
        self.assertNotEqual(code, 0, out)
        self.assertIn(f".github/workflows/{name}", out)
        self.assertIn("driver-opts sets image=mirror.gcr.io", out)
        self.assertIn("must use ./.github/actions/pull-pinned-buildkit", out)

    def test_a38fdc237_e2e_ci_shape_fails(self):
        self.assertOldShapeFails("e2e-ci.yml", A38FDC237_E2E_CI)

    def test_a38fdc237_standalone_two_line_shape_fails(self):
        self.assertOldShapeFails("standalone-ci.yml", A38FDC237_STANDALONE_CI)

    def test_a38fdc237_helm_sha_pinned_shape_fails(self):
        self.assertOldShapeFails("helm-ci.yml", A38FDC237_HELM_CI)

    def test_the_pull_then_setup_buildx_shape_now_in_e2e_ci_passes(self):
        text = workflow(CHECKOUT, PULL_THEN_SETUP_BUILDX)
        self.assertPasses(text, 1, 1)
        code, out = check_repo({}, {"e2e-ci.yml": text})
        self.assertEqual(code, 0, out)
        self.assertIn("1 setup-buildx steps, 1 set image=, 0 problems.", out)

    def test_the_action_defaults_are_the_pins(self):
        text = checker.ACTION_FILE.read_text(encoding="utf-8")
        self.assertEqual(checker.check_action(text), [])
        self.assertTrue(checker.check_action(text.replace(checker.DIGEST, "sha256:" + "0" * 64)))
        self.assertTrue(checker.check_action(text.replace(checker.LOCAL_TAG, "localhost/other:v1")))

    def test_the_repository_passes(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(checker.main(), 0, out.getvalue())
        # Every image= line under .github/workflows belongs to a step the checker read.
        images, pinned = 0, 0
        for path in sorted((checker.ROOT / ".github/workflows").glob("*.y*ml")):
            text = path.read_text(encoding="utf-8")
            images += checker.check_text(text, path.name)[2]
            pinned += pinned_image_lines(text)
        self.assertGreater(images, 0)
        self.assertEqual(images, pinned)


FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$1" in
  pull)
    n=$(cat "$FAKE_COUNT" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$FAKE_COUNT"
    if [ "$n" -le "$FAKE_FAILS" ]; then
      echo "Quota exceeded for quota metric 'Requests'" >&2
      exit 1
    fi
    ;;
  image)
    printf '%s\\n' "$FAKE_REPO_DIGESTS"
    ;;
esac
"""
FAKE_TIMEOUT = """#!/bin/sh
echo "timeout $1" >> "$FAKE_LOG"
shift
exec "$@"
"""
FAKE_SLEEP = """#!/bin/sh
echo "$1" >> "$FAKE_SLEEPS"
"""


def action_script():
    """The action's `run: |` block, dedented, as the runner executes it."""
    text = checker.ACTION_FILE.read_text(encoding="utf-8")
    body = []
    for line in text.split("      run: |\n", 1)[1].splitlines():
        if line.strip() and not line.startswith("        "):
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


class Action(unittest.TestCase):
    def run_action(self, fails, repo_digests=None):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            stubs = temp / "bin"
            stubs.mkdir()
            for name, body in (("docker", FAKE_DOCKER), ("timeout", FAKE_TIMEOUT), ("sleep", FAKE_SLEEP)):
                (stubs / name).write_text(body)
                (stubs / name).chmod(0o755)
            for name in ("log", "sleeps", "summary"):
                (temp / name).write_text("")
            digests = repo_digests or f'["mirror.gcr.io/moby/buildkit@{checker.DIGEST}"]'
            env = {
                "PATH": f"{stubs}:{os.environ['PATH']}",
                "DIGEST": checker.DIGEST,
                "LOCAL_TAG": checker.LOCAL_TAG,
                "GITHUB_STEP_SUMMARY": str(temp / "summary"),
                "FAKE_LOG": str(temp / "log"),
                "FAKE_COUNT": str(temp / "count"),
                "FAKE_SLEEPS": str(temp / "sleeps"),
                "FAKE_FAILS": str(fails),
                "FAKE_REPO_DIGESTS": digests,
            }
            proc = subprocess.run(["bash", "-c", action_script()], env=env, capture_output=True, text=True)
            log = (temp / "log").read_text().splitlines()
            sleeps = [int(s) for s in (temp / "sleeps").read_text().split()]
            return proc, log, sleeps, (temp / "summary").read_text()

    def pulls(self, log):
        return [line.split()[1] for line in log if line.startswith("pull ")]

    def test_the_mirror_answers_first(self):
        proc, log, sleeps, summary = self.run_action(fails=0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.pulls(log), [f"mirror.gcr.io/moby/buildkit@{checker.DIGEST}"])
        self.assertIn("timeout 120", log)
        self.assertIn(f"tag mirror.gcr.io/moby/buildkit@{checker.DIGEST} {checker.LOCAL_TAG}", log)
        self.assertEqual(sleeps, [])
        self.assertIn("mirror.gcr.io/moby/buildkit", summary)

    def test_docker_hub_answers_after_the_mirror_fails_three_times(self):
        proc, log, sleeps, summary = self.run_action(fails=3)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sources = [pull.split("@")[0] for pull in self.pulls(log)]
        self.assertEqual(sources, ["mirror.gcr.io/moby/buildkit"] * 3 + ["docker.io/moby/buildkit"])
        self.assertEqual(sleeps, [15, 30, 45])
        self.assertIn("docker.io/moby/buildkit", summary)
        self.assertNotIn("mirror.gcr.io", summary)

    def test_six_failures_fail_the_step(self):
        proc, log, sleeps, summary = self.run_action(fails=6)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(self.pulls(log)), 6)
        self.assertEqual(sleeps, [15, 30, 45, 15, 30])
        self.assertIn("::error::Could not pull", proc.stdout)
        self.assertFalse(any(line.startswith("tag ") for line in log))
        self.assertEqual(summary, "")

    def test_a_tag_without_the_pinned_digest_fails(self):
        other = f'["mirror.gcr.io/moby/buildkit@sha256:{"0" * 64}"]'
        proc, log, sleeps, summary = self.run_action(fails=0, repo_digests=other)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not carry", proc.stdout)
        self.assertEqual(summary, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
