"""Tests for check_public_cache_inputs.py.

Each case builds a small repo tree in a temp dir (the e2e-cache workflow and
the Dockerfile its matrix names), then runs the checker on it. The last test
of CleanInputs runs the checker on this repository.
"""

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import check_public_cache_inputs as checker  # noqa: E402

CLEAN_DOCKERFILE = """\
FROM python:3.11
ARG IMAGE_VARIANT=slim
ARG VERSION=dev
ENV PIP_NO_CACHE_DIR=1 \\
    PYTHONUNBUFFERED=1
RUN echo hi
"""

WORKFLOW = """\
name: Publish E2E build cache
jobs:
  publish:
    strategy:
      matrix:
        include:
          # a comment line
          - {tag: backend, context: app, file: app/Dockerfile}
          - {tag: slim, context: app, file: app/Dockerfile, args: IMAGE_VARIANT=slim}
    steps:
      - uses: actions/checkout@v4
      - uses: docker/login-action@v3
        with:
          password: ${{ github.token }}
      - uses: docker/build-push-action@v5
        with:
          context: ${{ matrix.context }}
          file: ${{ matrix.file }}
          build-args: ${{ matrix.args }}
          outputs: type=cacheonly
      - run: echo after
"""


def run_on(workflow=WORKFLOW, dockerfile=CLEAN_DOCKERFILE):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".github/workflows").mkdir(parents=True)
        (root / ".github/workflows/e2e-cache.yml").write_text(workflow)
        (root / "app").mkdir()
        (root / "app/Dockerfile").write_text(dockerfile)
        return checker.run(root)


class CleanInputs(unittest.TestCase):
    def test_clean_tree_passes(self):
        # github.token in the login step is how the cache is written.
        self.assertEqual(run_on(), [])

    def test_this_repository_passes(self):
        self.assertEqual(checker.run(SCRIPTS.parents[1]), [])


class BuildStep(unittest.TestCase):
    def assert_fails(self, workflow, needle):
        problems = run_on(workflow)
        self.assertTrue(any(needle in p for p in problems), problems)

    def test_secrets_input(self):
        w = WORKFLOW.replace("          outputs:", "          secrets: |\n            x=${{ secrets.X }}\n          outputs:")
        self.assert_fails(w, "sets `secrets`")

    def test_secret_files_input(self):
        w = WORKFLOW.replace("          outputs:", "          secret-files: |\n            x=./x\n          outputs:")
        self.assert_fails(w, "secret-files")

    def test_secret_envs_input(self):
        w = WORKFLOW.replace("          outputs:", "          secret-envs: X=Y\n          outputs:")
        self.assert_fails(w, "secret-envs")

    def test_secrets_reference_in_build_args(self):
        w = WORKFLOW.replace("${{ matrix.args }}", "${{ secrets.NPM }}")
        self.assert_fails(w, "reads a secret")

    def test_token_in_build_args(self):
        w = WORKFLOW.replace("${{ matrix.args }}", "X=${{ github.token }}")
        self.assert_fails(w, "reads a secret")

    def test_commented_secret_is_ignored(self):
        w = WORKFLOW.replace("          outputs:", "          # secrets: nope\n          outputs:")
        self.assertEqual(run_on(w), [])

    def test_step_with_name_before_uses(self):
        w = WORKFLOW.replace(
            "      - uses: docker/build-push-action@v5\n",
            "      - name: Build\n        uses: docker/build-push-action@v5\n",
        ).replace("          outputs:", "          secret-envs: X=Y\n          outputs:")
        self.assert_fails(w, "secret-envs")

    def test_secret_in_a_later_step_is_not_the_build_step(self):
        w = WORKFLOW.replace("echo after", "echo ${{ secrets.X }}")
        self.assertEqual(run_on(w), [])

    def test_no_build_step_is_a_failure(self):
        self.assert_fails(WORKFLOW.replace("docker/build-push-action", "docker/other-action"), "no docker/build-push-action")

    def test_wrapped_matrix_entry_is_read(self):
        w = WORKFLOW.replace(
            "          - {tag: slim, context: app, file: app/Dockerfile, args: IMAGE_VARIANT=slim}\n",
            "          - {\n              tag: slim,\n              file: app/Dockerfile,\n              args: NPM_TOKEN=x,\n            }\n",
        )
        self.assert_fails(w, "matrix build arg `NPM_TOKEN`")

    def test_unreadable_matrix_entry_is_a_failure(self):
        w = WORKFLOW.replace(
            "          - {tag: backend, context: app, file: app/Dockerfile}\n",
            "          - tag: backend\n            file: app/Dockerfile\n",
        )
        self.assert_fails(w, "not a flow mapping")


class MatrixArgs(unittest.TestCase):
    def test_secret_like_names_fail(self):
        names = ("NPM_TOKEN", "api_key", "DB_PASSWORD", "PASSWD", "AWS_CREDENTIALS", "SENTRY_DSN", "PRIVATE_X", "GH_AUTH", "MY_SECRET")
        for name in names:
            with self.subTest(name=name):
                w = WORKFLOW.replace("args: IMAGE_VARIANT=slim", f"args: {name}=x")
                self.assertTrue(any("matrix build arg" in p for p in run_on(w)))

    def test_existing_args_pass(self):
        w = WORKFLOW.replace("args: IMAGE_VARIANT=slim", "args: VITE_INSIGHTS_HUB=on")
        self.assertEqual(run_on(w), [])


class Dockerfiles(unittest.TestCase):
    def assert_fails(self, dockerfile, needle):
        problems = run_on(dockerfile=dockerfile)
        self.assertTrue(any(needle in p for p in problems), problems)

    def test_arg_name(self):
        self.assert_fails(CLEAN_DOCKERFILE + "ARG NPM_TOKEN\n", "ARG `NPM_TOKEN`")

    def test_arg_with_default(self):
        self.assert_fails(CLEAN_DOCKERFILE + "ARG api_key=abc\n", "ARG `api_key`")

    def test_env_name(self):
        self.assert_fails(CLEAN_DOCKERFILE + "ENV DB_PASSWORD=x\n", "ENV `DB_PASSWORD`")

    def test_env_in_continuation(self):
        self.assert_fails("FROM x\nENV A=1 \\\n    SENTRY_DSN=y \\\n    B=2\n", "ENV `SENTRY_DSN`")

    def test_legacy_env_form(self):
        self.assert_fails(CLEAN_DOCKERFILE + "ENV SECRET_THING value\n", "ENV `SECRET_THING`")

    def test_lowercase_instruction(self):
        self.assert_fails(CLEAN_DOCKERFILE + "arg gh_token\n", "`gh_token`")

    def test_secret_mount(self):
        self.assert_fails(CLEAN_DOCKERFILE + "RUN --mount=type=secret,id=npm npm ci\n", "--mount")

    def test_ssh_mount(self):
        self.assert_fails(CLEAN_DOCKERFILE + "RUN --mount=type=ssh git clone x\n", "--mount")

    def test_cache_mount_is_fine(self):
        self.assertEqual(run_on(dockerfile=CLEAN_DOCKERFILE + "RUN --mount=type=cache,target=/c true\n"), [])

    def test_commented_arg_is_ignored(self):
        self.assertEqual(run_on(dockerfile=CLEAN_DOCKERFILE + "# ARG NPM_TOKEN\n"), [])

    def test_value_mentioning_a_secret_word_is_fine(self):
        self.assertEqual(run_on(dockerfile=CLEAN_DOCKERFILE + "ENV MODE=token\n"), [])

    def test_missing_dockerfile_is_a_failure(self):
        w = WORKFLOW.replace("file: app/Dockerfile}\n", "file: app/Missing}\n", 1)
        self.assertTrue(any("not found" in p for p in run_on(w)))

    def test_every_matrix_file_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".github/workflows").mkdir(parents=True)
            w = WORKFLOW.replace("file: app/Dockerfile}\n", "file: other/Dockerfile}\n", 1)
            (root / ".github/workflows/e2e-cache.yml").write_text(w)
            (root / "app").mkdir()
            (root / "app/Dockerfile").write_text(CLEAN_DOCKERFILE)
            (root / "other").mkdir()
            (root / "other/Dockerfile").write_text(CLEAN_DOCKERFILE + "ARG X_TOKEN\n")
            problems = checker.run(root)
        self.assertTrue(any("other/Dockerfile" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
