"""Image conventions (TESTING.md, "Image conventions"; deploy/images.toml):
OCI labels, base-image pinning, user, HEALTHCHECK and STOPSIGNAL of every
published image, the health probes, and the build workflows that feed the
labels."""

from __future__ import annotations

import contextlib
import fnmatch
import functools
import http.server
import importlib.util
import io
import json
import os
import re
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

# images-ci uses Python 3.11's stdlib parser. Full deploy discovery also
# supports the updater's Python 3.9 floor with test-only tomli==2.2.1.
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

APACHE = "Apache-2.0"
WITH_EE = "Apache-2.0 AND LicenseRef-FutureAGI-Enterprise-1.0"
INHERITED = object()  # set by the image this one is built FROM
HAVE_YAML = importlib.util.find_spec("yaml") is not None  # CI installs PyYAML

# Dockerfile -> what deploy/images.toml and the images page promise for its image.
IMAGES = {
    "futureagi/Dockerfile.oss": {
        "licenses": WITH_EE,
        "user": "1000:1000",
        "stopsignal": "SIGTERM",
        "healthcheck": True,
        "floating": set(),
    },
    "deploy/standalone/Dockerfile": {
        "licenses": WITH_EE,
        # Root is a documented exception: bin/start hands /data to uid 10001
        # and drops to it before any program runs.
        "user": "root",
        "stopsignal": "SIGTERM",
        "healthcheck": True,
        # :latest, which stays on v1.68; local builds pass their own images
        # and a release passes digests.
        "floating": {
            "BACKEND_IMAGE",
            "FRONTEND_IMAGE",
            "FI_COLLECTOR_IMAGE",
            "AGENTCC_GATEWAY_IMAGE",
        },
    },
    "frontend/Dockerfile": {
        "licenses": APACHE,
        "user": "101:101",
        "stopsignal": "SIGQUIT",
        "healthcheck": True,
        "floating": set(),
    },
    "fi-collector/Dockerfile": {
        "licenses": APACHE,
        "user": "nonroot:nonroot",
        "stopsignal": "SIGTERM",
        "healthcheck": True,
        "floating": set(),
    },
    "agentcc-gateway/Dockerfile": {
        "licenses": APACHE,
        "user": "65532:65532",
        "stopsignal": "SIGTERM",
        "healthcheck": True,
        "floating": set(),
    },
    # Root is a documented exception
    # (https://docs.futureagi.com/docs/self-hosting/images#users); Helm runs it as 1000.
    "futureagi/model_serving/Dockerfile.oss": {
        "licenses": APACHE,
        "user": "root",
        "stopsignal": "SIGTERM",
        "healthcheck": True,
        "floating": set(),
    },
    "futureagi/code-executor/Dockerfile": {
        "licenses": APACHE,
        "user": "65534:65534",
        "stopsignal": "SIGTERM",
        "healthcheck": True,
        # An immutable version tag, published before the release builds this.
        "floating": {"CODE_EXECUTOR_BASE"},
    },
    "futureagi/code-executor/Dockerfile.base": {
        "licenses": APACHE,
        "user": None,
        "stopsignal": None,
        "healthcheck": False,
        "floating": set(),
    },
    "Dockerfile.simulation-runner": {
        "licenses": WITH_EE,
        "user": INHERITED,
        "stopsignal": INHERITED,
        "healthcheck": INHERITED,
        "floating": {"BACKEND_IMAGE"},
    },
}

FIXED_LABELS = {
    "org.opencontainers.image.source": "https://github.com/future-agi/future-agi",
    "org.opencontainers.image.url": "https://futureagi.com",
    "org.opencontainers.image.documentation": "https://docs.futureagi.com/docs/self-hosting/images",
    "org.opencontainers.image.vendor": "Future AGI",
    "org.opencontainers.image.version": "${VERSION}",
    "org.opencontainers.image.revision": "${REVISION}",
    "org.opencontainers.image.created": "${CREATED}",
}


def instructions(path: Path) -> list[tuple[str, str]]:
    """(KEYWORD, arguments) per instruction; continuations joined, comments dropped."""
    result, buffer = [], ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if stripped.startswith("#") or (not buffer and not stripped):
            continue  # Docker drops comment lines, also inside a continuation
        if raw.rstrip().endswith("\\"):
            buffer += raw.rstrip()[:-1] + " "
            continue
        keyword, _, rest = (buffer + raw).strip().partition(" ")
        result.append((keyword.upper(), rest.strip()))
        buffer = ""
    return result


def final_stage(path: Path) -> list[tuple[str, str]]:
    steps = instructions(path)
    last_from = max(i for i, (keyword, _) in enumerate(steps) if keyword == "FROM")
    return steps[last_from + 1 :]


def labels(stage: list[tuple[str, str]]) -> dict[str, str]:
    found = {}
    for keyword, rest in stage:
        if keyword == "LABEL":
            found.update(re.findall(r'([A-Za-z0-9._-]+)="([^"]*)"', rest))
    return found


def exec_form(rest: str) -> list[str]:
    value = json.loads(rest)
    assert isinstance(value, list) and value, rest
    return value


class DockerfileConventions(unittest.TestCase):
    def test_every_published_image_has_the_oci_labels(self):
        for name, spec in IMAGES.items():
            with self.subTest(dockerfile=name):
                found = labels(final_stage(ROOT / name))
                for key, value in FIXED_LABELS.items():
                    self.assertEqual(found.get(key), value, key)
                self.assertEqual(
                    found.get("org.opencontainers.image.licenses"), spec["licenses"]
                )
                for key in ("title", "description"):
                    self.assertTrue(found.get(f"org.opencontainers.image.{key}"), key)

    def test_label_args_come_after_every_layer(self):
        # A changed VERSION/REVISION/CREATED must only change the image
        # config: no RUN (whose cache key includes the args in scope) and no
        # other layer may follow their declaration.
        for name in IMAGES:
            with self.subTest(dockerfile=name):
                stage = final_stage(ROOT / name)
                declared = [
                    i
                    for i, (keyword, rest) in enumerate(stage)
                    if keyword == "ARG"
                    and re.match(r"(VERSION|REVISION|CREATED)\b", rest)
                ]
                self.assertEqual(len(declared), 3)
                layers = [
                    i
                    for i, (keyword, _) in enumerate(stage)
                    if keyword in {"RUN", "COPY", "ADD"}
                ]
                self.assertLess(max(layers, default=-1), min(declared))
                # Not global either: a global ARG reaches every stage's FROM.
                steps = instructions(ROOT / name)
                first_from = next(
                    i for i, (keyword, _) in enumerate(steps) if keyword == "FROM"
                )
                for _, rest in steps[:first_from]:
                    self.assertFalse(
                        re.match(r"(VERSION|REVISION|CREATED)\b", rest), rest
                    )

    def test_base_images_are_digest_pinned_args(self):
        for name, spec in IMAGES.items():
            with self.subTest(dockerfile=name):
                steps = instructions(ROOT / name)
                stages = set()
                declared_defaults = {}
                for keyword, rest in steps:
                    if keyword == "ARG":
                        arg, _, default = rest.partition("=")
                        # ARG B=${A}: B is pinned exactly as A is.
                        alias = re.fullmatch(r"\$\{([A-Z_]+)\}", default)
                        if alias:
                            self.assertIn(alias[1], declared_defaults, arg)
                            default = declared_defaults[alias[1]]
                        declared_defaults[arg] = default
                        if (
                            arg.endswith("_IMAGE") or arg.endswith("_BASE")
                        ) and default:
                            if arg in spec["floating"]:
                                self.assertNotIn(
                                    "@sha256:", default, f"{arg} is listed as floating"
                                )
                            else:
                                self.assertRegex(default, r"@sha256:[0-9a-f]{64}$", arg)
                    if keyword == "FROM":
                        words = [
                            w for w in rest.split() if not w.startswith("--platform=")
                        ]
                        image = words[0]
                        stage_prefix = image.split("${", 1)[0]
                        self.assertTrue(
                            image.startswith("${")
                            or image == "scratch"
                            or image in stages
                            or (
                                stage_prefix
                                and any(s.startswith(stage_prefix) for s in stages)
                            ),
                            f"FROM {image}: name the base in a pinned ARG",
                        )
                        if len(words) == 3 and words[1].upper() == "AS":
                            stages.add(words[2])

    def test_user_stopsignal_and_healthcheck(self):
        for name, spec in IMAGES.items():
            with self.subTest(dockerfile=name):
                stage = final_stage(ROOT / name)
                users = [rest for keyword, rest in stage if keyword == "USER"]
                signals = [rest for keyword, rest in stage if keyword == "STOPSIGNAL"]
                checks = [rest for keyword, rest in stage if keyword == "HEALTHCHECK"]
                if spec["user"] in (None, INHERITED):
                    self.assertEqual(users, [])
                else:
                    self.assertEqual(users[-1:], [spec["user"]])
                if spec["stopsignal"] in (None, INHERITED):
                    self.assertEqual(signals, [])
                else:
                    self.assertEqual(signals, [spec["stopsignal"]])
                if spec["healthcheck"] is True:
                    self.assertEqual(len(checks), 1)
                    options, _, command = checks[0].partition(" CMD ")
                    for option in (
                        "--interval=",
                        "--timeout=",
                        "--start-period=",
                        "--retries=",
                    ):
                        self.assertIn(option, options)
                    exec_form(command)
                else:
                    self.assertEqual(checks, [])

    def test_entrypoint_and_cmd_use_exec_form_with_absolute_paths(self):
        for name in IMAGES:
            with self.subTest(dockerfile=name):
                for keyword, rest in final_stage(ROOT / name):
                    if keyword == "ENTRYPOINT":
                        argv = exec_form(rest)
                        program = argv[1] if argv[0] == "bash" else argv[0]
                        self.assertTrue(program.startswith("/"), argv)
                    elif keyword == "CMD":
                        exec_form(rest)

    def test_the_go_images_ship_the_same_probe(self):
        sources = {
            name: probe_source(ROOT / name)
            for name in ("fi-collector/Dockerfile", "agentcc-gateway/Dockerfile")
        }
        self.assertEqual(len(set(sources.values())), 1)
        self.assertIn("package main", next(iter(sources.values())))

    def test_hadolint_config_ignores_only_package_pins(self):
        text = (ROOT / ".hadolint.yaml").read_text(encoding="utf-8")
        self.assertEqual(
            set(re.findall(r"^\s*-\s*(\S+)", text, re.M)), {"DL3008", "DL3018"}
        )

    def test_frontend_yarn_install_cleans_cache_in_the_same_layer(self):
        runs = [
            rest
            for keyword, rest in instructions(ROOT / "frontend/Dockerfile")
            if keyword == "RUN" and "yarn install" in rest
        ]
        self.assertGreaterEqual(len(runs), 1)
        for command in runs:
            self.assertIn("yarn cache clean", command)


def yaml_jobs(workflow: Path) -> dict:
    import yaml

    return yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]


def probe_source(dockerfile: Path) -> str:
    """The Go source the Dockerfile's `printf ... > main.go` writes."""
    for keyword, rest in instructions(dockerfile):
        if (
            keyword == "RUN"
            and "> main.go" in rest
            and rest.startswith("printf '%s\\n'")
        ):
            command = rest.split("> main.go", 1)[
                0
            ]  # the printf, without the redirect and build
            return subprocess.run(
                ["sh", "-c", command], capture_output=True, text=True, check=True
            ).stdout
    raise AssertionError(f"{dockerfile}: no healthcheck probe source")


# ---------------------------------------------------------------------------
# Go services: one digest-pinned Go image for every Go stage, both
# Dockerfile.base files and go.mod, and the runtime CA bundle from it
# ---------------------------------------------------------------------------

# Service directory -> the ARG naming the image its commands compile in.
GO_SERVICES = {"agentcc-gateway": "BUILDER_IMAGE", "fi-collector": "BUILD_IMAGE"}
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


def named_stages(path: Path) -> dict[str, tuple[str, list[tuple[str, str]]]]:
    """Stage name -> (the image it is built FROM, its instructions)."""
    found, steps = {}, []
    for keyword, rest in instructions(path):
        if keyword != "FROM":
            steps.append((keyword, rest))
            continue
        words = [w for w in rest.split() if not w.startswith("--platform=")]
        steps = []
        if len(words) == 3 and words[1].upper() == "AS":
            found[words[2]] = (words[0], steps)
    return found


def single_base(path: Path) -> str:
    """The image a single-stage Dockerfile is built FROM."""
    ((image,),) = [
        [w for w in rest.split() if not w.startswith("--platform=")][:1]
        for keyword, rest in instructions(path)
        if keyword == "FROM"
    ]
    return image


class GoServiceToolchain(unittest.TestCase):
    def test_every_go_stage_and_base_uses_one_pinned_image(self):
        pins = set()
        for service, builder in GO_SERVICES.items():
            with self.subTest(service=service):
                dockerfile = ROOT / service / "Dockerfile"
                go_image = arg_default(dockerfile, "GO_IMAGE")
                self.assertRegex(
                    go_image, r"^golang:\d+\.\d+\.\d+-alpine@sha256:[0-9a-f]{64}$"
                )
                # The default builder is the pinned image itself; a published
                # dependency base is named by an explicit build argument.
                self.assertEqual(arg_default(dockerfile, builder), "${GO_IMAGE}")
                self.assertEqual(
                    {image for image, _ in named_stages(dockerfile).values()},
                    {"${GO_IMAGE}", f"${{{builder}}}"},
                )
                base = single_base(ROOT / service / "Dockerfile.base")
                self.assertEqual(base, go_image)
                pins.update({go_image, base})
        self.assertEqual(len(pins), 1, pins)

    def test_go_mod_names_the_release_of_the_pinned_image(self):
        # Under GOTOOLCHAIN=local the `go` line is a floor: a builder image
        # with an older Go stops there instead of compiling with it, and CI's
        # setup-go (go-version-file) tests with the release the images ship.
        for service in GO_SERVICES:
            with self.subTest(service=service):
                go_image = arg_default(ROOT / service / "Dockerfile", "GO_IMAGE")
                match = re.match(r"golang:(\d+\.\d+\.\d+)-", go_image)
                self.assertIsNotNone(match, go_image)
                module = (ROOT / service / "go.mod").read_text(encoding="utf-8")
                self.assertEqual(
                    re.findall(r"(?m)^go (\S+)$", module), [match.group(1)]
                )
                self.assertEqual(re.findall(r"(?m)^toolchain\b.*$", module), [])

    def test_collector_e2e_prerequisites_match_go_mod(self):
        module = (ROOT / "fi-collector/go.mod").read_text(encoding="utf-8")
        (minimum,) = re.findall(r"(?m)^go (\S+)$", module)
        guide = ROOT / "futureagi/docs/E2E_TESTS.md"
        runner = ROOT / "futureagi/scripts/run-e2e.sh"
        for source, text in (
            (guide, guide.read_text(encoding="utf-8")),
            (runner, subprocess.check_output(["bash", runner, "--help"], text=True)),
        ):
            with self.subTest(source=source):
                versions = re.findall(r"(?m)^(?:# *)?- Go (\d\S*)", text)
                self.assertEqual(versions, [f"{minimum}+"])

    def test_the_go_stages_keep_the_pinned_toolchain(self):
        for service, builder in GO_SERVICES.items():
            with self.subTest(service=service):
                stages = named_stages(ROOT / service / "Dockerfile")
                (compile_steps,) = [
                    steps
                    for image, steps in stages.values()
                    if image == f"${{{builder}}}"
                ]
                base = instructions(ROOT / service / "Dockerfile.base")
                for steps in (compile_steps, base):
                    env = ("ENV", "GOTOOLCHAIN=local")
                    self.assertIn(env, steps)
                    runs = [
                        i for i, (keyword, _) in enumerate(steps) if keyword == "RUN"
                    ]
                    self.assertTrue(runs)
                    self.assertLess(steps.index(env), min(runs))

    def test_the_runtime_ca_bundle_comes_from_the_pinned_go_image(self):
        # Both services ship the CA bundle of GO_IMAGE, whatever builder image
        # a build names.
        for service in GO_SERVICES:
            with self.subTest(service=service):
                dockerfile = ROOT / service / "Dockerfile"
                copies = [
                    rest.split()
                    for keyword, rest in final_stage(dockerfile)
                    if keyword == "COPY" and CA_BUNDLE in rest
                ]
                self.assertEqual(len(copies), 1, copies)
                source, *paths = copies[0]
                self.assertEqual(paths, [CA_BUNDLE, CA_BUNDLE])
                self.assertTrue(source.startswith("--from="), source)
                stage = source.removeprefix("--from=")
                self.assertEqual(named_stages(dockerfile)[stage][0], "${GO_IMAGE}")


# ---------------------------------------------------------------------------
# Backend variants (futureagi/Dockerfile.oss IMAGE_VARIANT)
# ---------------------------------------------------------------------------

BACKEND = ROOT / "futureagi" / "Dockerfile.oss"
VARIANT_SCRIPT = ROOT / "futureagi" / "docker" / "image-variant.sh"
VARIANT_ARGS = (
    "EXTRAS",
    "FFMPEG_FLAVOR",
    "WITH_GIT",
    "WITH_UV",
    "SLIM_SITE_PACKAGES",
    "STRIP_SO",
    "NLTK_DATA_PROFILE",
)
# The groups that were base dependencies before the image-size split, so the
# default variant ships what earlier releases did, pii (Presidio), and
# prompt-opt (Optuna, GEPA).
STANDARD_EXTRAS = "sandbox,billing,ops,gcp,langchain,rabbitmq,localizer,pii,prompt-opt"
# Slim keeps only the lightweight prompt-opt group so Standalone supports all
# prompt optimization algorithms out of the box.
SLIM_EXTRAS = "prompt-opt"


def resolve_variant(**env: str) -> subprocess.CompletedProcess:
    """Source docker/image-variant.sh as a RUN step does; print what it exports."""
    clean = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **env}
    names = " ".join(f"{n}=${n}" for n in ("IMAGE_VARIANT", *VARIANT_ARGS))
    return subprocess.run(
        ["sh", "-c", f'. "$0" && echo {names}', str(VARIANT_SCRIPT)],
        env=clean,
        capture_output=True,
        text=True,
        check=False,
    )


def resolved(**env: str) -> dict[str, str]:
    proc = resolve_variant(**env)
    assert proc.returncode == 0, proc.stderr
    return dict(pair.split("=", 1) for pair in proc.stdout.split())


def _load_module(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackendVariants(unittest.TestCase):
    def test_standard_is_the_default_and_feature_complete(self):
        expected = {
            "IMAGE_VARIANT": "standard",
            "EXTRAS": STANDARD_EXTRAS,
            "FFMPEG_FLAVOR": "minimal",
            "WITH_GIT": "true",
            "WITH_UV": "true",
            "SLIM_SITE_PACKAGES": "0",
            "STRIP_SO": "0",
            "NLTK_DATA_PROFILE": "full",
        }
        self.assertEqual(resolved(), expected)
        self.assertEqual(resolved(IMAGE_VARIANT=""), expected)
        self.assertEqual(resolved(IMAGE_VARIANT="standard"), expected)

    def test_standard_can_still_select_debian_ffmpeg(self):
        got = resolved(IMAGE_VARIANT="standard", FFMPEG_FLAVOR="debian")
        self.assertEqual(got["FFMPEG_FLAVOR"], "debian")

    def test_slim_is_the_lean_build(self):
        self.assertEqual(
            resolved(IMAGE_VARIANT="slim"),
            {
                "IMAGE_VARIANT": "slim",
                "EXTRAS": SLIM_EXTRAS,
                "FFMPEG_FLAVOR": "minimal",
                "WITH_GIT": "false",
                "WITH_UV": "false",
                "SLIM_SITE_PACKAGES": "1",
                "STRIP_SO": "1",
                "NLTK_DATA_PROFILE": "minimal",
            },
        )

    def test_an_explicit_per_feature_arg_wins(self):
        got = resolved(IMAGE_VARIANT="slim", EXTRAS="sandbox", WITH_GIT="true")
        self.assertEqual((got["EXTRAS"], got["WITH_GIT"]), ("sandbox", "true"))
        self.assertEqual(got["WITH_UV"], "false")  # the rest keep slim's value
        self.assertEqual(resolved(IMAGE_VARIANT="slim", EXTRAS="none")["EXTRAS"], "")
        got = resolved(EXTRAS="none", WITH_UV="false", FFMPEG_FLAVOR="none")
        self.assertEqual(
            (got["EXTRAS"], got["WITH_UV"], got["FFMPEG_FLAVOR"]), ("", "false", "none")
        )
        self.assertEqual(got["WITH_GIT"], "true")

    def test_unknown_values_fail_the_build(self):
        for env in (
            {"IMAGE_VARIANT": "lean"},
            {"FFMPEG_FLAVOR": "static"},
            {"WITH_GIT": "yes"},
            {"WITH_UV": "1"},
            {"SLIM_SITE_PACKAGES": "true"},
            {"STRIP_SO": "no"},
            {"NLTK_DATA_PROFILE": "tiny"},
            {"EXTRAS": "sandbox; rm -rf /"},
        ):
            with self.subTest(**env):
                proc = resolve_variant(**env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertTrue(proc.stderr.strip())

    def test_standard_extras_exist_and_the_smoke_test_checks_them(self):
        pyproject = (ROOT / "futureagi" / "pyproject.toml").read_text(encoding="utf-8")
        optional = pyproject.split("[project.optional-dependencies]", 1)[1]
        groups = set(re.findall(r"^([a-z][a-z0-9-]*) = \[", optional, re.M))
        smoke = _load_module(ROOT / "futureagi" / "docker" / "runtime_smoke.py")
        for group in STANDARD_EXTRAS.split(","):
            with self.subTest(group=group):
                self.assertIn(group, groups)
                self.assertTrue(smoke.EXTRA_MODULES[group])

    def test_published_image_checks_import_every_standard_extra(self):
        # The release leg and verify-image-contents.sh re-check the pushed
        # image; each imports a module of every group the smoke test covers.
        smoke = _load_module(ROOT / "futureagi" / "docker" / "runtime_smoke.py")
        for path in (
            WORKFLOWS / "release-images.yml",
            ROOT / "scripts" / "verify-image-contents.sh",
        ):
            text = path.read_text(encoding="utf-8")
            (probe,) = re.findall(r'"import (daytona, [a-z0-9_, ]+)"', text)
            imported = {name.strip() for name in probe.split(",")}
            for group in STANDARD_EXTRAS.split(","):
                with self.subTest(path=path.name, group=group):
                    self.assertTrue(imported & set(smoke.EXTRA_MODULES[group]))

    def test_every_image_check_imports_the_model_the_pii_scrubber_loads(self):
        # Presidio without the spaCy model fails at the first span of a project
        # with PII redaction on, so each check imports the model the scrubber
        # names, not only some module of the pii group.
        scrubber = (
            ROOT / "futureagi" / "tracer" / "utils" / "pii_scrubber.py"
        ).read_text(encoding="utf-8")
        (model,) = re.findall(r'"model_name": "([a-z0-9_]+)"', scrubber)
        smoke = _load_module(ROOT / "futureagi" / "docker" / "runtime_smoke.py")
        self.assertIn(model, smoke.EXTRA_MODULES["pii"])
        for path in (
            WORKFLOWS / "release-images.yml",
            ROOT / "scripts" / "verify-image-contents.sh",
        ):
            text = path.read_text(encoding="utf-8")
            (probe,) = re.findall(r'"import (daytona, [a-z0-9_, ]+)"', text)
            imported = {name.strip() for name in probe.split(",")}
            with self.subTest(path=path.name):
                self.assertLessEqual(set(smoke.EXTRA_MODULES["pii"]), imported)

    def test_every_image_check_imports_prompt_opt_packages(self):
        smoke = _load_module(ROOT / "futureagi" / "docker" / "runtime_smoke.py")
        prompt_opt = set(smoke.EXTRA_MODULES["prompt-opt"])
        self.assertEqual(prompt_opt, {"optuna", "gepa"})
        self.assertLessEqual(
            set(SLIM_EXTRAS.split(",")), set(STANDARD_EXTRAS.split(","))
        )
        for path in (
            WORKFLOWS / "release-images.yml",
            ROOT / "scripts" / "verify-image-contents.sh",
        ):
            text = path.read_text(encoding="utf-8")
            (standard_probe,) = re.findall(r'"import (daytona, [a-z0-9_, ]+)"', text)
            (slim_probe,) = re.findall(r'"import (optuna, [a-z0-9_, ]+)"', text)
            for variant, probe in (("standard", standard_probe), ("slim", slim_probe)):
                imported = {name.strip() for name in probe.split(",")}
                with self.subTest(path=path.name, variant=variant):
                    self.assertLessEqual(prompt_opt, imported)

    def test_ffmpeg_stages_match_the_variant_defaults(self):
        # FROM picks the ffmpeg stage before any RUN could source the script.
        aliases = {}
        for keyword, rest in instructions(BACKEND):
            words = rest.split()
            if keyword == "FROM" and len(words) == 3 and words[1].upper() == "AS":
                aliases[words[2]] = words[0]
        self.assertEqual(aliases["ffmpeg"], "ffmpeg-${FFMPEG_FLAVOR:-${IMAGE_VARIANT}}")
        for variant in ("standard", "slim"):
            with self.subTest(variant=variant):
                flavor = resolved(IMAGE_VARIANT=variant)["FFMPEG_FLAVOR"]
                self.assertEqual(aliases[f"ffmpeg-{variant}"], f"ffmpeg-{flavor}")
        for flavor in ("minimal", "debian", "none"):
            self.assertIn(f"ffmpeg-{flavor}", aliases)

    def test_release_and_handoff_checks_expect_the_variant_defaults(self):
        variants = {v: resolved(IMAGE_VARIANT=v) for v in ("standard", "slim")}
        flavors = {v: got["FFMPEG_FLAVOR"] for v, got in variants.items()}
        workflow = (WORKFLOWS / "release-backend.yml").read_text(encoding="utf-8")
        (expected,) = re.findall(r"^ +EXPECTED_FFMPEG_FLAVOR: (.+)$", workflow, re.M)
        # One constant serves both variants, so they must share a flavor.
        self.assertEqual(flavors["standard"], flavors["slim"])
        self.assertEqual(expected, flavors["standard"])
        # The E2E handoff proves the loaded image is standard, not slim.
        handoff = (ROOT / ".github" / "scripts" / "image_handoff.py").read_text(
            encoding="utf-8"
        )
        (marker,) = re.findall(r'ffmpeg-flavor\)" = (\w+);', handoff)
        self.assertEqual(marker, flavors["standard"])
        for tool, arg in (("uv", "WITH_UV"), ("git", "WITH_GIT")):
            with self.subTest(tool=tool):
                self.assertIn(f"command -v {tool} >/dev/null;", handoff)
                self.assertEqual(variants["standard"][arg], "true")
                self.assertEqual(variants["slim"][arg], "false")

    def test_variant_args_default_to_the_variant(self):
        steps = instructions(BACKEND)
        first_from = next(i for i, (k, _) in enumerate(steps) if k == "FROM")
        global_args = dict(
            rest.partition("=")[::2] for k, rest in steps[:first_from] if k == "ARG"
        )
        self.assertEqual(global_args["IMAGE_VARIANT"], "standard")
        for keyword, rest in steps:
            if keyword != "ARG":
                continue
            name, has_default, default = rest.partition("=")
            if name in VARIANT_ARGS and has_default:
                with self.subTest(arg=name):
                    self.assertEqual(default, '""', "empty = the variant's value")
        declared = {rest.partition("=")[0] for k, rest in steps if k == "ARG"}
        self.assertLessEqual(set(VARIANT_ARGS), declared)

    def test_every_step_reading_a_variant_arg_resolves_it_first(self):
        for keyword, rest in instructions(BACKEND):
            read = [n for n in VARIANT_ARGS if f"${n}" in rest or f"${{{n}}}" in rest]
            if keyword == "RUN" and read:
                with self.subTest(run=rest[:60]):
                    self.assertRegex(
                        rest, r"^(set -eux;\s+)?\.\s+\S*/image-variant\.sh", read
                    )

    def test_the_dependency_layer_is_shared_by_both_variants(self):
        # No variant ARG is in scope when requirements.txt installs, so both
        # variants reuse one cached layer (and one registry cache).
        builder = instructions(BACKEND)
        start = next(
            i
            for i, (k, rest) in enumerate(builder)
            if k == "FROM" and rest.endswith("AS builder")
        )
        install = next(
            i
            for i, (k, rest) in enumerate(builder)
            if i > start and k == "RUN" and "-r requirements.txt" in rest
        )
        in_scope = [rest for k, rest in builder[start:install] if k == "ARG"]
        self.assertEqual(in_scope, [])

    def test_service_version_is_image_metadata(self):
        stage = final_stage(BACKEND)
        version_arg = next(
            i
            for i, (k, rest) in enumerate(stage)
            if k == "ARG" and rest.startswith("VERSION")
        )
        env = [
            i
            for i, (k, rest) in enumerate(stage)
            if k == "ENV" and rest == "SERVICE_VERSION=${VERSION}"
        ]
        self.assertEqual(len(env), 1)
        self.assertGreater(env[0], version_arg)

    def test_the_simulation_runner_refuses_a_base_without_sandbox_sdks(self):
        steps = final_stage(ROOT / "Dockerfile.simulation-runner")
        runs = [rest for keyword, rest in steps if keyword == "RUN"]
        self.assertEqual(runs[0], 'python -c "import daytona, e2b" && git --version')
        self.assertIn("/opt/alk-venv", runs[1])


# ---------------------------------------------------------------------------
# Backend images built FROM futureagi/future-agi-base (docker-compose
# .distributed.dev.yml builds the root Dockerfile)
# ---------------------------------------------------------------------------

FUTURE_AGI_BASE_DOCKERFILES = ("Dockerfile", "futureagi/Dockerfile")


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def project_pins() -> dict[str, set[str]]:
    """Package -> the exact versions requirements.txt and the extras pin."""
    pins: dict[str, set[str]] = {}
    requirements = (ROOT / "futureagi" / "requirements.txt").read_text("utf-8")
    for name, version in re.findall(
        r"(?m)^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==(\S+)", requirements
    ):
        pins.setdefault(_normalized(name), set()).add(version)
    pyproject = (ROOT / "futureagi" / "pyproject.toml").read_text("utf-8")
    for name, version in re.findall(
        r'"([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^";\s]+)', pyproject
    ):
        pins.setdefault(_normalized(name), set()).add(version)
    return pins


FUTURE_AGI_BASE_IMAGE = "futureagi/future-agi-base:v1.0.6"

# What FUTURE_AGI_BASE_IMAGE ships of the packages the pinned upgrades need
# newer releases of (`pip list` in the image). pip moves such a package to its
# newest release on the day the layer is built unless the layer pins it, so
# each one that futureagi/uv.lock has at another version is pinned too. Find
# them with a dry run of the layer on the base:
#   pip install --dry-run --report report.json "<each requirement>"
# and refresh this map when the base image or the pins change.
FUTURE_AGI_BASE_VERSIONS = {
    "aiohttp": "3.14.3",
    "boto3": "1.42.28",
    "botocore": "1.42.28",
    "pydantic-settings": "2.12.0",
    "python-dotenv": "1.2.1",
    "s3transfer": "0.16.0",
    "urllib3": "2.7.0",
    "yarl": "1.22.0",
}


def locked_versions() -> dict[str, str]:
    lock = tomllib.loads((ROOT / "futureagi" / "uv.lock").read_text("utf-8"))
    return {_normalized(p["name"]): p["version"] for p in lock["package"]}


def pip_requirements(command: str) -> list[str]:
    """The requirements of a `pip install` command, however each is quoted."""
    words = shlex.split(command)
    if words[:2] != ["pip", "install"]:
        raise ValueError(f"not a pip install: {command!r}")
    options = [w for w in words[2:] if w.startswith("-")]
    if set(options) - {"--no-cache-dir"}:
        # An option may take a value (-r FILE, --index-url URL) that would
        # otherwise be read as a requirement.
        raise ValueError(f"unexpected pip options: {options}")
    return [w for w in words[2:] if not w.startswith("-")]


class FutureAgiBaseDockerfiles(unittest.TestCase):
    """The packages these Dockerfiles install over future-agi-base
    until a base rebuilt from requirements.txt replaces it."""

    def pip_install(self, name: str) -> tuple[int, str]:
        steps = instructions(ROOT / name)
        # Every step that installs Python packages, in any form, must be the
        # one RUN these tests read, or a floor in another one goes unchecked.
        installs = [
            (index, rest)
            for index, (keyword, rest) in enumerate(steps)
            if keyword == "RUN"
            and re.search(r"\b(?:pip3?|uv\s+pip|uv)\s+(?:install|add|sync)\b", rest)
        ]
        self.assertEqual(len(installs), 1, installs)
        ((index, rest),) = installs
        self.assertTrue(rest.startswith("pip install"), rest)
        return index, rest

    def test_the_comments_name_the_pinned_litellm_and_base(self):
        for name in FUTURE_AGI_BASE_DOCKERFILES:
            with self.subTest(dockerfile=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                (litellm,) = re.findall(r'"litellm==(\d+\.\d+)\.\d+"', text)
                noted = re.findall(r"^#.*\blitellm (\d+\.\d+)\.x\b", text, re.MULTILINE)
                self.assertTrue(noted)
                self.assertEqual(set(noted), {litellm})
                (base,) = re.findall(
                    r"^FROM futureagi/future-agi-base:(\S+)", text, re.MULTILINE
                )
                replaced = re.findall(
                    r"^#.*\breplaces (v\d+\.\d+\.\d+)", text, re.MULTILINE
                )
                self.assertTrue(replaced)
                self.assertEqual(set(replaced), {base})

    def test_the_pins_are_installed_before_the_source_copy(self):
        for name in FUTURE_AGI_BASE_DOCKERFILES:
            with self.subTest(dockerfile=name):
                index, _ = self.pip_install(name)
                steps = instructions(ROOT / name)
                first_copy = next(
                    i for i, (keyword, _) in enumerate(steps) if keyword == "COPY"
                )
                self.assertLess(index, first_copy)

    def test_the_pins_match_the_project(self):
        pins = project_pins()
        for name in FUTURE_AGI_BASE_DOCKERFILES:
            mirrored = [
                match.groups()
                for requirement in self.requirements(name)
                if (
                    match := re.fullmatch(
                        r"([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==(.+)", requirement
                    )
                )
            ]
            self.assertTrue(mirrored)
            for package, version in mirrored:
                with self.subTest(dockerfile=name, package=package):
                    self.assertEqual(pins.get(_normalized(package)), {version})

    def requirements(self, name: str) -> list[str]:
        _, rest = self.pip_install(name)
        return pip_requirements(rest)

    def test_every_argument_of_the_install_is_read_whatever_its_quoting(self):
        self.assertEqual(
            pip_requirements("""pip install --no-cache-dir "a==1" 'b>=2' c[x]==3"""),
            ["a==1", "b>=2", "c[x]==3"],
        )
        for unknown in ("-r requirements.txt", "--index-url https://example.org"):
            with self.subTest(option=unknown), self.assertRaises(ValueError):
                pip_requirements(f'pip install {unknown} "a==1"')

    def test_every_requirement_is_pinned_exactly(self):
        # A floor lets pip pick whatever is newest at build time, so two
        # builds of one commit can differ; pins keep the layer reproducible.
        for name in FUTURE_AGI_BASE_DOCKERFILES:
            requirements = self.requirements(name)
            self.assertTrue(requirements)
            for requirement in requirements:
                with self.subTest(dockerfile=name, requirement=requirement):
                    self.assertRegex(
                        requirement, r"^[A-Za-z0-9_.-]+(\[[^\]]*\])?==[^=<>!~,]+$"
                    )

    def test_the_base_image_is_the_one_its_versions_describe(self):
        for name in FUTURE_AGI_BASE_DOCKERFILES:
            with self.subTest(dockerfile=name):
                ((base,),) = [
                    rest.split()[:1]
                    for keyword, rest in instructions(ROOT / name)
                    if keyword == "FROM"
                ]
                self.assertEqual(base, FUTURE_AGI_BASE_IMAGE)

    def test_dependencies_the_base_has_older_releases_of_are_pinned(self):
        locked = locked_versions()
        for name in FUTURE_AGI_BASE_DOCKERFILES:
            pinned = {
                _normalized(package): version
                for package, version in re.findall(
                    r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==(.+)$",
                    "\n".join(self.requirements(name)),
                    re.MULTILINE,
                )
            }
            for package, base_version in FUTURE_AGI_BASE_VERSIONS.items():
                if locked[package] == base_version:
                    continue
                with self.subTest(dockerfile=name, package=package):
                    self.assertEqual(pinned.get(package), locked[package])


# ---------------------------------------------------------------------------
# Notes that name the version a pin was checked with follow the pin
# ---------------------------------------------------------------------------


def arg_default(path: Path, name: str) -> str:
    ((value,),) = [
        [rest.partition("=")[2]]
        for keyword, rest in instructions(path)
        if keyword == "ARG" and rest.partition("=")[0] == name
    ]
    return value


def setup_uv_versions(workflow: Path) -> list[str | None]:
    """The `version` input of every astral-sh/setup-uv step (None: not set)."""
    lines = workflow.read_text(encoding="utf-8").splitlines()
    versions = []
    for i, line in enumerate(lines):
        if not re.match(r"^\s*(?:- )?uses: astral-sh/setup-uv@", line):
            continue
        step_indent = len(line) - len(line.lstrip(" -"))
        version = None
        for following in lines[i + 1 :]:
            stripped = following.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(following) - len(following.lstrip(" "))
            if indent < step_indent or stripped.startswith("- "):
                break
            if match := re.match(r"""version:\s*["']?([^"'\s]+)""", stripped):
                version = match.group(1)
        versions.append(version)
    return versions


class PinnedVersionNotes(unittest.TestCase):
    def test_setup_uv_versions_are_read_whatever_the_key_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp) / "w.yml"
            workflow.write_text(
                "steps:\n"
                "  - uses: astral-sh/setup-uv@v5\n"
                "    with:\n"
                "      enable-cache: true\n"
                '      version: "1.2.3"\n'
                "  - uses: astral-sh/setup-uv@v5\n"
                "  - name: other\n"
                "    with:\n"
                "      version: 9\n"
                "  - uses: astral-sh/setup-uv@v5\n"
                "    with:\n"
                '      version: "4.5.6"\n'
                "      enable-cache: true\n",
                encoding="utf-8",
            )
            self.assertEqual(setup_uv_versions(workflow), ["1.2.3", None, "4.5.6"])

    def test_the_images_and_backend_ci_share_one_uv(self):
        oss = ROOT / "futureagi" / "Dockerfile.oss"
        serving = ROOT / "futureagi" / "model_serving" / "Dockerfile.oss"
        pinned = {
            re.fullmatch(
                r"ghcr\.io/astral-sh/uv:([^@]+)@sha256:[0-9a-f]{64}",
                arg_default(path, "UV_IMAGE"),
            ).group(1)
            for path in (oss, serving)
        }
        self.assertEqual(len(pinned), 1)
        ci = setup_uv_versions(WORKFLOWS / "backend-ci.yml")
        # Steps that name no version run whatever uv is current (see the PR
        # notes); every version that is named must be the images' uv.
        named = {version for version in ci if version is not None}
        self.assertTrue(named)
        self.assertEqual(named, pinned)
        notes = re.findall(
            r'^# Same uv as backend-ci\.yml \(astral-sh/setup-uv version "([^"]+)"\)',
            oss.read_text(encoding="utf-8"),
            re.MULTILINE,
        ) + re.findall(
            r"^# checked with uv (\S+) ",
            serving.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        self.assertEqual(len(notes), 2)
        self.assertEqual(set(notes), pinned)

    def test_the_code_executor_notes_name_the_pinned_base(self):
        text = (ROOT / "futureagi" / "code-executor" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        (pinned,) = re.findall(
            r"^ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:(v[^@\s]+)",
            text,
            re.MULTILINE,
        )
        noted = re.findall(
            r"^#.*futureagi/code-executor-base:(v[^@\s]+)", text, re.MULTILINE
        )
        self.assertTrue(noted)
        self.assertEqual(set(noted), {pinned})

    def test_the_nginx_note_names_the_pinned_image(self):
        path = ROOT / "frontend" / "Dockerfile"
        pinned = arg_default(path, "NGINX_IMAGE").partition("@")[0]
        noted = re.findall(
            r"^#\s+(nginx:\S+-alpine-slim) ->",
            path.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        self.assertEqual(noted, [pinned])

    def test_the_base_setuptools_goes_before_the_builder_packages_arrive(self):
        # COPY merges directories, so the python image's own setuptools has to
        # be deleted first or its dist-info stays next to the builder's.
        steps = final_stage(ROOT / "futureagi" / "Dockerfile.oss")
        site = "/usr/local/lib/python3.11/site-packages"
        (copy,) = [
            i
            for i, (keyword, rest) in enumerate(steps)
            if keyword == "COPY" and rest.startswith(f"--from=builder {site} ")
        ]
        removals = [
            i
            for i, (keyword, rest) in enumerate(steps)
            if keyword == "RUN"
            and rest.split()[:2] == ["rm", "-rf"]
            and {f"{site}/setuptools", f"{site}/setuptools-*.dist-info"}
            <= set(rest.split())
        ]
        self.assertEqual(len(removals), 1)
        self.assertLess(removals[0], copy)


# ---------------------------------------------------------------------------
# Build-time scripts of the backend image (futureagi/docker)
# ---------------------------------------------------------------------------

SMOKE = ROOT / "futureagi" / "docker" / "runtime_smoke.py"
PRUNE = ROOT / "futureagi" / "docker" / "prune_test_dirs.py"
MP3_ENCODERS = 'echo " A..... libmp3lame           libmp3lame MP3 (MPEG audio layer 3)"'


class RuntimeSmoke(unittest.TestCase):
    """runtime_smoke.py against stand-in modules, NLTK data and discovery
    documents, and fake uv/git/ffmpeg/ffprobe on PATH."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        self.tool_log = Path(tmp.name) / "tools.log"
        self.smoke = _load_module(SMOKE)
        self.missing: set[str] = set()
        self.docs: list[str] = []
        self.resources: list[str] = []

    def tool(self, name: str, script: str = "") -> None:
        path = self.bin / name
        path.write_text(
            f'#!/bin/sh\necho "{name} $*" >> "{self.tool_log}"\n{script}\n',
            encoding="utf-8",
        )
        path.chmod(0o755)

    def ran(self) -> list[str]:
        if not self.tool_log.exists():
            return []
        return self.tool_log.read_text(encoding="utf-8").splitlines()

    def get_static_doc(self, api: str, version: str):
        self.docs.append(f"{api}.{version}")
        return None if f"{api}.{version}" in self.missing else "{}"

    def find(self, resource: str) -> str:
        self.resources.append(resource)
        if resource in self.missing:
            raise LookupError(resource)
        return resource

    def modules(self) -> dict:
        extras = [m for group in self.smoke.EXTRA_MODULES.values() for m in group]
        fakes = {
            name: None if name in self.missing else types.ModuleType(name)
            for name in (*self.smoke.MODULES, *extras)
        }
        discovery_cache = types.ModuleType("googleapiclient.discovery_cache")
        discovery_cache.get_static_doc = self.get_static_doc
        nltk = types.ModuleType("nltk")
        nltk.data = types.SimpleNamespace(find=self.find)
        fakes.update(
            {
                "googleapiclient": types.ModuleType("googleapiclient"),
                "googleapiclient.discovery_cache": discovery_cache,
                "nltk": nltk,
            }
        )
        return fakes

    def run_smoke(self, env: dict, missing=(), as_script: bool = False):
        """(exit code or message, stdout) of one run, as the RUN step sees it."""
        self.missing = set(missing)
        self.docs.clear()
        self.resources.clear()
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"PATH": str(self.bin), **env}, clear=True),
            mock.patch.dict(sys.modules, self.modules()),
            contextlib.redirect_stdout(out),
        ):
            try:
                if as_script:
                    runpy.run_path(str(SMOKE), run_name="__main__")
                else:
                    self.smoke.main()
            except SystemExit as exit_:
                return exit_.code, out.getvalue()
        return 0, out.getvalue()

    def test_a_feature_complete_standard_runtime_passes(self):
        for name in ("uv", "git", "ffprobe"):
            self.tool(name)
        self.tool("ffmpeg", MP3_ENCODERS)

        code, out = self.run_smoke(resolved(), as_script=True)

        self.assertEqual((code, out), (0, "runtime smoke test: OK\n"))
        self.assertEqual(
            self.docs,
            ["servicecontrol.v1", "cloudcommerceprocurement.v1", "drive.v3"],
        )
        self.assertEqual(
            self.resources,
            [*self.smoke.NLTK_RESOURCES, *self.smoke.NLTK_FULL_RESOURCES],
        )
        self.assertEqual(
            self.ran(),
            [
                "ffmpeg -hide_banner -version",
                "ffprobe -hide_banner -version",
                "ffmpeg -hide_banner -encoders",
            ],
        )

    def test_a_slim_runtime_needs_no_extras_uv_git_or_full_data(self):
        self.tool("ffprobe")
        self.tool("ffmpeg", MP3_ENCODERS)
        extras = {m for group in self.smoke.EXTRA_MODULES.values() for m in group}

        code, out = self.run_smoke(
            resolved(IMAGE_VARIANT="slim", EXTRAS="none"),
            missing={*extras, *self.smoke.NLTK_FULL_RESOURCES, "drive.v3"},
        )

        self.assertEqual((code, out), (0, "runtime smoke test: OK\n"))
        self.assertEqual(
            self.docs, ["servicecontrol.v1", "cloudcommerceprocurement.v1"]
        )
        self.assertEqual(self.resources, list(self.smoke.NLTK_RESOURCES))

    def test_a_slim_runtime_requires_only_prompt_opt_extra(self):
        self.tool("ffprobe")
        self.tool("ffmpeg", MP3_ENCODERS)
        slim_groups = set(SLIM_EXTRAS.split(","))
        non_slim_extras = {
            m
            for group, modules in self.smoke.EXTRA_MODULES.items()
            if group not in slim_groups
            for m in modules
        }

        code, out = self.run_smoke(
            resolved(IMAGE_VARIANT="slim"),
            missing={*non_slim_extras, *self.smoke.NLTK_FULL_RESOURCES, "drive.v3"},
        )

        self.assertEqual((code, out), (0, "runtime smoke test: OK\n"))
        self.assertEqual(
            self.docs, ["servicecontrol.v1", "cloudcommerceprocurement.v1"]
        )
        self.assertEqual(self.resources, list(self.smoke.NLTK_RESOURCES))
        for variant in ("standard", "slim"):
            with self.subTest(variant=variant):
                code, _ = self.run_smoke(
                    resolved(IMAGE_VARIANT=variant),
                    missing={"optuna", "gepa"},
                )
                self.assertIn("import optuna: ModuleNotFoundError", code)
                self.assertIn("import gepa: ModuleNotFoundError", code)

    def test_every_missing_piece_is_reported_and_fails_the_build(self):
        self.tool("git")
        stderr = "0" * 600 + " libavcodec.so.61: cannot open shared object file"
        self.tool("ffprobe", f'printf "%s\\n" "{stderr}" >&2; exit 127')
        self.tool("ffmpeg", 'echo " A..... libshine MP3 (MPEG audio layer 3)"')
        # The standard variant, but only one extra group and git not wanted.
        env = {**resolved(), "EXTRAS": "billing", "WITH_GIT": "false"}

        code, out = self.run_smoke(
            env,
            missing={"litellm", "stripe", "daytona", "drive.v3", "corpora/omw-1.4/"},
        )

        self.assertEqual(out, "")
        header, *failures = code.split("\n  ")
        self.assertEqual(header, "runtime smoke test FAILED:")
        self.assertTrue(failures[0].startswith("import litellm: ModuleNotFoundError"))
        # daytona is missing too, but the sandbox group was not asked for.
        self.assertTrue(failures[1].startswith("import stripe: ModuleNotFoundError"))
        self.assertEqual(
            failures[2:],
            [
                "googleapiclient discovery document drive.v3 missing",
                "NLTK resource corpora/omw-1.4/ missing",
                "uv on PATH: None, WITH_UV=True",
                f"git on PATH: '{self.bin / 'git'}', WITH_GIT=False",
                "ffprobe -version: " + (stderr + "\n")[-500:],
                "ffmpeg has no libmp3lame encoder",
            ],
        )

    def test_sql_workbench_dependencies_are_core_in_both_variants(self):
        self.assertIn("sqlglot", self.smoke.MODULES)
        self.assertIn("pyarrow.parquet", self.smoke.MODULES)
        self.tool("ffprobe")
        self.tool("ffmpeg", MP3_ENCODERS)
        for variant in ("standard", "slim"):
            with self.subTest(variant=variant):
                code, _ = self.run_smoke(
                    resolved(IMAGE_VARIANT=variant),
                    missing={"sqlglot", "pyarrow.parquet"},
                )
                self.assertIn("import sqlglot: ModuleNotFoundError", code)
                self.assertIn("import pyarrow.parquet: ModuleNotFoundError", code)

    def test_every_core_module_is_imported(self):
        self.tool("ffprobe")
        self.tool("ffmpeg", MP3_ENCODERS)
        # nltk stays: its stand-in also serves the data lookups.
        core = [m for m in self.smoke.MODULES if m != "nltk"]

        code, _ = self.run_smoke(resolved(IMAGE_VARIANT="slim"), missing=core)

        reported = [
            line.split(":", 1)[0].removeprefix("import ")
            for line in code.split("\n  ")[1:]
        ]
        self.assertEqual(reported, core)

    def test_ffmpeg_none_means_no_ffmpeg_on_path(self):
        env = resolved(IMAGE_VARIANT="slim", FFMPEG_FLAVOR="none")
        self.assertEqual(self.run_smoke(env)[0], 0)

        self.tool("ffmpeg", MP3_ENCODERS)
        code, _ = self.run_smoke(env)

        self.assertEqual(
            code,
            "runtime smoke test FAILED:\n  FFMPEG_FLAVOR=none but ffmpeg is on PATH",
        )
        self.assertEqual(self.ran(), [])


class PruneTestDirs(unittest.TestCase):
    """prune_test_dirs.py on a stand-in site-packages."""

    REMOVED = ("pandas/tests", "numpy/linalg/tests", "tests", "selfref/tests")
    KEPT = (
        "elevenlabs/conversational_ai/tests",
        "absref/api/tests",
        "strref/api/tests",
        "lazy/tests",
        "parentref/tests",
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sp = Path(tmp.name) / "site-packages"
        files = {
            # Test suites nothing imports.
            "pandas/core/frame.py": "import numpy\n",
            "pandas/tests/test_frame.py": "x" * 1_200_000,
            "numpy/__init__.py": "from . import linalg\n",
            "numpy/linalg/tests/test_linalg.py": "x" * 300_000,
            "tests/__init__.py": "",
            # References that do not count: test code and helpers of the same
            # distribution, a relative import above its top level, and
            # another distribution.
            "selfref/conftest.py": "import selfref.tests\n",
            "selfref/testing.py": "from selfref.tests import fixtures\n",
            "selfref/deep.py": "from ...tests import fixtures\n",
            "selfref/tests/test_a.py": "from selfref.tests import fixtures\n",
            "other/uses_pandas.py": "import pandas.tests\n",
            # `tests` subpackages the runtime imports.
            "elevenlabs/conversational_ai/__init__.py": "from .tests import Client\n",
            "elevenlabs/conversational_ai/tests/__init__.py": "class Client: ...\n",
            "absref/client.py": "import absref.api.tests\n",
            "absref/api/tests/__init__.py": "",
            "strref/registry.py": 'PLUGINS = ["strref.api.tests"]\n',
            "strref/api/tests/__init__.py": "",
            "lazy/__init__.py": '_SUBMODULES = {"TestsApi": ".tests"}\n',
            "lazy/tests/__init__.py": "",
            "parentref/sub/mod.py": "from ..tests import helper\n",
            "parentref/tests/helper.py": "",
            # `test` is never pruned: django/test is a runtime package.
            "django/test/client.py": "",
        }
        for rel, text in files.items():
            path = self.sp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        # Unreadable modules are skipped; symlinks are not counted as freed.
        (self.sp / "pandas" / "broken.py").symlink_to(self.sp / "missing.py")
        self.outside = Path(tmp.name) / "big.bin"
        self.outside.write_bytes(b"\0" * 5_000_000)
        (self.sp / "pandas" / "tests" / "big.bin").symlink_to(self.outside)

    def run_prune(self, *args: str) -> list[str]:
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", [str(PRUNE), str(self.sp), *args]),
            contextlib.redirect_stdout(out),
        ):
            runpy.run_path(str(PRUNE), run_name="__main__")
        return out.getvalue().splitlines()

    def assert_keeping(self, lines: list[str]) -> None:
        self.assertEqual(
            sorted(lines),
            sorted(
                f"prune_test_dirs: keeping {os.path.join(*rel.split('/'))} "
                "(imported by its package)"
                for rel in self.KEPT
            ),
        )

    def test_removes_suites_and_keeps_runtime_tests_packages(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _load_module(PRUNE).main(str(self.sp))
        lines = out.getvalue().splitlines()

        self.assert_keeping(lines[:-1])
        self.assertEqual(
            lines[-1], "prune_test_dirs: removed 4 test directories (1.5 MB), kept 5"
        )
        for rel in self.REMOVED:
            self.assertFalse((self.sp / rel).exists(), rel)
        for rel in (*self.KEPT, "django/test", "pandas/core/frame.py"):
            self.assertTrue((self.sp / rel).exists(), rel)
        self.assertTrue(self.outside.exists())

    def test_dry_run_reports_without_removing(self):
        lines = self.run_prune("--dry-run")

        self.assert_keeping(lines[:-1])
        self.assertEqual(
            lines[-1],
            "prune_test_dirs: would remove 4 test directories (1.5 MB), kept 5",
        )
        for rel in (*self.REMOVED, *self.KEPT):
            self.assertTrue((self.sp / rel).is_dir(), rel)


class NonRootBackend(unittest.TestCase):
    def test_every_path_the_app_writes_belongs_to_appuser(self):
        # The same list the Helm chart mounts an emptyDir on (read-only root).
        env_tpl = (
            ROOT / "deploy" / "helm" / "futureagi" / "templates" / "_env.tpl"
        ).read_text(encoding="utf-8")
        block = env_tpl.split('define "futureagi.python.writablePaths"', 1)[1]
        block = block.split("{{- end -}}", 1)[0]
        paths = re.findall(r":\s*/app/backend/(\S+)", block)
        self.assertIn("tfc/logs", paths)
        final = [rest for keyword, rest in final_stage(BACKEND) if keyword == "RUN"][-1]
        mkdir, chown = final.split("chown appuser:appuser", 1)
        for path in paths:
            with self.subTest(path=path):
                self.assertIn(path, chown.split())
                if path.startswith("tfc/"):
                    self.assertIn(path, mkdir.split())

    def test_the_code_directories_stay_root_owned(self):
        # Python imports from the project root, so only the paths above may be
        # appuser's: never /app or the project root, where the app could add
        # a module that a later process imports.
        runs = [rest for keyword, rest in final_stage(BACKEND) if keyword == "RUN"]
        # Any spelling: options before the owner, and the user by name or uid.
        owner = r"(?:appuser|1000)(?::(?:appuser|1000)?)?"
        chowns = [
            targets.split()
            for run in runs
            for targets in re.findall(
                rf"\bchown\s+(?:-{{1,2}}[A-Za-z-]+\s+)*{owner}\s+([^&;|]+)", run
            )
        ]
        code_dirs = (".", "./", "/app", "/app/", "/app/backend", "/app/backend/")
        self.assertTrue(chowns)
        for targets in chowns:
            with self.subTest(targets=targets):
                for code_dir in code_dirs:
                    self.assertNotIn(code_dir, targets)


class VerifyImageContents(unittest.TestCase):
    """scripts/verify-image-contents.sh picks its checks by variant; a fake
    `docker` answers like the image it is asked about."""

    # Independent command output fixture; the two minimal recipes share a
    # version, but only the second has the additional codec implementations.
    OLD_ENC = "libmp3lame pcm_u8 pcm_s16le pcm_s24le pcm_s32le pcm_f32le pcm_mulaw pcm_alaw mjpeg png"
    OLD_DEC = (
        "aac aac_latm ac3 eac3 alac amrnb amrwb flac mp2 mp2float mp3 mp3float "
        "opus vorbis wmav1 wmav2 adpcm_ima_wav adpcm_ms gsm_ms h264 hevc mpeg1video "
        "mpeg2video mpeg4 vp8 vp9 mjpeg png wrapped_avframe"
    )

    @classmethod
    def setUpClass(cls):
        # Keep integration tests offline even in a depth-one CI checkout. The
        # release and HEAD intentionally disagree; never tag the real checkout.
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.repo = Path(tmp.name)
        for name in (
            "scripts/verify-image-contents.sh",
            "scripts/oss-media-contract.py",
            "futureagi/Dockerfile.oss",
            ".github/workflows/release-images.yml",
            "futureagi/docker/image-variant.sh",
            "futureagi/docker/ffmpeg/configure-minimal.sh",
        ):
            path = cls.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)

        def git(*args):
            subprocess.run(
                [
                    "git",
                    "-C",
                    cls.repo,
                    "-c",
                    "user.name=fixture",
                    "-c",
                    "user.email=fixture@invalid",
                    *args,
                ],
                check=True,
                capture_output=True,
            )

        git("init")
        docker = cls.repo / "futureagi/Dockerfile.oss"
        workflow = cls.repo / ".github/workflows/release-images.yml"
        variant_sources = docker.read_text(), workflow.read_text()
        workflow.write_text("""jobs:
  build:
    uses: ./.github/workflows/build-image.yml
    strategy:
      matrix:
        include:
          - {name: backend, image: futureagi/future-agi, context: ./futureagi, dockerfile: ./futureagi/Dockerfile.oss}
    with:
      image: ${{ matrix.image }}
      context: ${{ matrix.context }}
      dockerfile: ${{ matrix.dockerfile }}
      version: ${{ needs.guard.outputs.version }}
      ref: ${{ github.ref }}
""")
        base = "FROM python:3.11-slim-bookworm"
        install = (
            "RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git "
            "&& rm -rf /var/lib/apt/lists/* && apt-get clean"
        )
        for tag, stages in [
            ("v1.34.0", [base, install]),
            ("v1.42.0", [base + " AS builder", base, install]),
            ("v1.42.1", [base + " AS builder", install, base]),
            ("v1.42.2", [base, install, "  from python:3.11-slim-bookworm"]),
        ]:
            docker.write_text("\n".join(stages) + "\n")
            git("add", ".")
            git("commit", "-m", "matrix release " + tag)
            git("tag", tag)
        docker.write_text(variant_sources[0])
        workflow.write_text(variant_sources[1])
        config = cls.repo / "futureagi/docker/ffmpeg/configure-minimal.sh"
        current = config.read_text()
        old = current
        for key, names in [("ENCODERS", cls.OLD_ENC), ("DECODERS", cls.OLD_DEC)]:
            old = re.sub(
                "^" + key + r'="[a-z0-9_\s]+"$', f'{key}="{names}"', old, flags=re.M
            )
        config.write_text(old)
        git("add", ".")
        git("commit", "-m", "old minimal configuration")
        git("tag", "v1.56.1")
        git("tag", "v1.59.1")
        config.write_text(current)
        git("commit", "-am", "current minimal configuration")
        git("tag", "v2.0.0")

    FAKE_DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$DOCKER_LOG"
# Execute the real probe with simulated command paths and package metadata.
if [ "$1" = run ] && [ "${10}" = -ec ]; then
  bash -ec '
    command() { echo "$FAKE_BIN/$2"; }
    test() { case "$1" in -e) [ -n "${FAKE_MARKER:-}" ] ;; -s) return 0 ;; *) [ "$@" ] ;; esac; }
    cat() { echo "$FAKE_MARKER"; }
    dpkg-query() { printf "%032d  usr/bin/%s\n" 0 ffmpeg 0 ffprobe; }
    md5sum() { read -r digest file; [ "$file" != "${BAD_CHECKSUM:-}" ]; }
    media() {
      tool=$1; shift; enc=$OLD_ENC; dec="$OLD_DEC pcm_alaw pcm_s16be pcm_s16le pcm_mulaw pcm_f32be"
      if [ "${OLD_PAIR:-}" != yes ] && [ "${OLD_TOOL:-}" != "$tool" ]; then
        enc="$enc prores prores_aw prores_ks wavpack libaom_av1"
        dec="$dec speex cinepak prores wavpack libaom_av1"
      fi
      case "$*" in
        -version) echo "$tool version 7.1.6 Copyright"
          q=$(printf "\047")
          echo "configuration: --disable-everything --enable-encoder=$q$(echo "$enc" | tr " " ,)$q --enable-decoder=$q$(echo "$dec" | tr " " ,)$q ${EXTRA_CONFIG:-}" ;;
        *-demuxers) echo " D   wav WAV"; if [ "${OLD_PAIR:-}" != yes ] &&
          [ "${NO_WV:-}" != both ] && [ "${NO_WV:-}" != "$tool" ]; then echo " D   wv WavPack"; fi ;;
        *-encoders) for id in $enc; do echo " A..... ${id/libaom_av1/libaom-av1}"; done ;;
        *-decoders) for id in $dec; do [ "$id" = "${MISSING_DECODER:-}" ] || echo " V..... ${id/libaom_av1/libaom-av1}"; done ;;
      esac
    }
    ffmpeg() { media ffmpeg "$@"; }
    ffprobe() { media ffprobe "$@"; }
    '"${11}" sh "${13}" "${14}" "${15}" "${16}"
  exit $?
fi
case "$*" in
  *"org.opencontainers.image.version"*) printf '%s|\n' "${FAKE_LABEL+version=$FAKE_LABEL}"; exit 0 ;;
  *presidio_analyzer*) [ "$FAKE_VARIANT" = standard ] && [ "${MISSING_PII:-}" != yes ]; exit $? ;;
  *"import optuna, gepa"*) [ "${MISSING_PROMPT_OPT:-}" != yes ]; exit $? ;;
  *"command -v uv"*|*"command -v git"*|*"git --version"*|*"import daytona"*|*omw-1.4*|*get_static_doc*)
    [ "$FAKE_VARIANT" = standard ]; exit $? ;;
  *'test "$SERVICE_VERSION"'*) [ "$FAKE_VERSION" = "${13}" ]; exit $? ;;
  *"test -e /app/backend/ee/cloud"*) exit 1 ;;
esac
exit 0
"""

    def run_script(
        self, image: str, version="v1.59.1", **env: str
    ) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "docker"
            fake.write_text(self.FAKE_DOCKER, encoding="utf-8")
            fake.chmod(0o755)
            environment = {
                "PATH": f"{tmp}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "DOCKER_LOG": str(Path(tmp) / "log"),
                "OSS_IMAGE": image,
                "FAKE_VARIANT": "slim" if image.endswith("-slim") else "standard",
                "FAKE_VERSION": version,
                "OLD_ENC": self.OLD_ENC,
                "OLD_DEC": self.OLD_DEC,
                **env,
            }
            # Binaries sit where the flavor the verifier expects puts them.
            flavor = self.expected_flavor(image, version, environment)
            environment.setdefault(
                "FAKE_BIN", "/usr/bin" if flavor == "debian" else "/usr/local/bin"
            )
            proc = subprocess.run(
                [
                    "bash",
                    str(self.repo / "scripts" / "verify-image-contents.sh"),
                    version,
                    "oss",
                ],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            log = Path(tmp) / "log"
            proc.docker_log = log.read_text(encoding="utf-8") if log.exists() else ""
            return proc

    def expected_flavor(self, image: str, version: str, environment: dict) -> str:
        proc = subprocess.run(
            [
                "python3",
                "-I",
                str(self.repo / "scripts" / "oss-media-contract.py"),
                version,
                image,
                environment.get("OSS_VARIANT", ""),
                environment.get("EXPECTED_FFMPEG_FLAVOR", ""),
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.split()[1] if proc.returncode == 0 else ""

    def test_empty_duplicate_codec_option_is_rejected(self):
        for option in ("--enable-encoder=", "--enable-decoder="):
            with self.subTest(option=option):
                proc = self.run_script(
                    "futureagi/future-agi:local-slim",
                    OSS_VARIANT="slim",
                    EXPECTED_FFMPEG_FLAVOR="minimal",
                    EXTRA_CONFIG=option,
                )
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("FAIL: Active ffmpeg and ffprobe", proc.stdout)

    def test_old_pair_only_satisfies_the_old_build(self):
        image = "futureagi/future-agi:v1.59.1-slim"
        self.assertEqual(self.run_script(image, OLD_PAIR="yes").returncode, 0)
        substituted = self.run_script(image)
        self.assertEqual(substituted.returncode, 1, substituted.stdout)
        self.assertIn("FAIL: Active ffmpeg and ffprobe", substituted.stdout)
        override = dict(
            OSS_VARIANT="slim", EXPECTED_FFMPEG_FLAVOR="minimal", FAKE_MARKER="minimal"
        )
        for bad in (
            {"OLD_PAIR": "yes"},
            {"OLD_TOOL": "ffprobe"},
            {"MISSING_DECODER": "libaom_av1"},
            {"MISSING_DECODER": "pcm_s16le"},
        ):
            with self.subTest(bad=bad):
                proc = self.run_script(image, **override, **bad)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("FAIL: Active ffmpeg and ffprobe", proc.stdout)

    def test_wavpack_recipe_requires_wv_in_both_tools(self):
        image = "futureagi/future-agi:v2.0.0-slim"
        for missing in ("ffmpeg", "ffprobe", "both"):
            with self.subTest(missing=missing):
                proc = self.run_script(image, version="v2.0.0", NO_WV=missing)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("FAIL: Active ffmpeg and ffprobe", proc.stdout)

    def test_replaced_debian_ffprobe(self):
        # A `--build-arg FFMPEG_FLAVOR=debian` build: dpkg md5sums are checked.
        debian = dict(
            OSS_VARIANT="standard", EXPECTED_FFMPEG_FLAVOR="debian", FAKE_BIN="/usr/bin"
        )
        image = "futureagi/future-agi:local"
        intact = self.run_script(image, **debian)
        self.assertEqual(intact.returncode, 0, intact.stdout + intact.stderr)
        self.assertIn(
            "PASS: Active ffmpeg and ffprobe match expected debian", intact.stdout
        )
        proc = self.run_script(image, BAD_CHECKSUM="usr/bin/ffprobe", **debian)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("FAIL: Active ffmpeg and ffprobe", proc.stdout)

    def test_unknown_release_without_source_is_usage_error(self):
        proc = self.run_script("futureagi/future-agi:v99.0.0", version="v99.0.0")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(proc.docker_log)

    def test_digest_can_explicitly_pin_old_build_inputs(self):
        revision = subprocess.check_output(
            ["git", "-C", self.repo, "rev-parse", "refs/tags/v1.59.1"],
            text=True,
        ).strip()
        image = "futureagi/future-agi@sha256:" + "1" * 64
        env = dict(
            OSS_VARIANT="slim",
            EXPECTED_FFMPEG_FLAVOR="minimal",
            OLD_PAIR="yes",
            FAKE_VARIANT="slim",
            FAKE_BIN="/usr/local/bin",
        )
        self.assertEqual(
            self.run_script(image, OSS_BUILD_REVISION=revision, **env).returncode, 0
        )
        self.assertEqual(
            self.run_script(image, OSS_BUILD_REVISION="main", **env).returncode, 2
        )

    def test_ambiguous_release_build_arguments_are_not_guessed(self):
        resolve = runpy.run_path(str(ROOT / "scripts/oss-media-contract.py"))[
            "release_variant"
        ]
        workflow = (WORKFLOWS / "release-images.yml").read_text()
        for replacement in (
            "IMAGE_VARIANT=${{ inputs.variant }}",
            "IMAGE_VARIANT=slim\n        FFMPEG_FLAVOR=debian",
        ):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                resolve(
                    workflow.replace(
                        "        IMAGE_VARIANT=slim", "        " + replacement
                    ),
                    "-slim",
                    "standard",
                )

    def test_pre_variant_tag_uses_runtime_package_not_builder_package(self):
        for tag, suffix, expected in [
            ("v1.34.0", "", 0),
            ("v1.42.0", "", 0),
            ("v1.42.0", "-slim", 2),
            ("v1.42.1", "", 2),
            ("v1.42.2", "", 2),
        ]:
            with self.subTest(tag=tag, suffix=suffix):
                proc = self.run_script(
                    f"futureagi/future-agi:{tag}{suffix}", version=tag
                )
                self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
                if expected:
                    self.assertFalse(proc.docker_log)
                else:
                    self.assertIn(
                        "PASS: Active ffmpeg and ffprobe match expected debian",
                        proc.stdout,
                    )

    def test_historical_media_does_not_require_later_runtime_features(self):
        for tag, missing in [
            ("v1.42.0", {"FAKE_VERSION": ""}),
            ("v1.56.1", {"MISSING_PII": "yes", "OLD_PAIR": "yes"}),
        ]:
            with self.subTest(tag=tag):
                proc = self.run_script(
                    f"futureagi/future-agi:{tag}", version=tag, **missing
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("OSS verification scope: MEDIA_ONLY", proc.stdout)
                self.assertNotIn("SERVICE_VERSION", proc.docker_log)
                self.assertNotIn("presidio_analyzer", proc.docker_log)
                self.assertNotIn("--user 1000:1000", proc.docker_log)

    def test_archived_pre_variant_source(self):
        for revision in (
            "7ab0ad4e809d99281a46797dd10092b6d1bcc0eb",  # v1.34.0: one stage
            "0ba21537d449835392dc8301b4122936a79db307",  # v1.42.0: two stages
        ):
            with self.subTest(revision=revision):
                self.check_archived_pre_variant_source(revision)

    def check_archived_pre_variant_source(self, revision):
        if subprocess.run(
            ["git", "-C", ROOT, "cat-file", "-e", revision], capture_output=True
        ).returncode:
            self.skipTest("release history not present")
        helper = runpy.run_path(str(ROOT / "scripts/oss-media-contract.py"))
        self.assertEqual(
            helper["from_source"](ROOT, revision, False, "", "", ""),
            ("standard", "debian", "-", "-", "-", "MEDIA_ONLY"),
        )

    def test_archived_release_sources(self):
        # Exercise the actual release blobs when available in a history checkout.
        helper = runpy.run_path(str(ROOT / "scripts/oss-media-contract.py"))
        for tag, revision in [
            ("v1.56.1", "6840e44914cf7c85cd0ae65d98761f7728b8afcc"),
            ("v1.59.0", "08de8321155538f1a9295982dfd55dd93a1cfc98"),
        ]:
            with self.subTest(tag=tag):
                if subprocess.run(
                    ["git", "-C", ROOT, "cat-file", "-e", revision], capture_output=True
                ).returncode:
                    self.skipTest("release history not present")
                result = helper["from_source"](ROOT, revision, False, "", "", "")
                self.assertEqual(result[:2], ("standard", "debian"))
                result = helper["from_source"](ROOT, revision, False, "-slim", "", "")
                self.assertEqual(result[:2], ("slim", "minimal"))
                self.assertNotIn("libaom_av1", result[4].split(","))

    def test_the_default_tag_is_checked_as_feature_complete(self):
        proc = self.run_script("futureagi/future-agi:v2.0.0", version="v2.0.0")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("(standard variant)", proc.stdout)
        for check in ("Has uv", "Has git", "Has every NLTK package"):
            self.assertIn(f"PASS: {check}", proc.stdout)
        self.assertNotIn("No uv in the runtime image", proc.stdout)
        self.assertIn("Runtime version matches requested build (v2.0.0)", proc.stdout)
        self.assertIn("--user 1000:1000", proc.docker_log)

    def test_a_slim_tag_is_checked_as_lean(self):
        for image, env in (
            ("futureagi/future-agi:v2.0.0-slim", {"version": "v2.0.0"}),
            (
                "futureagi/future-agi:local-slim",
                {"OSS_VARIANT": "slim", "EXPECTED_FFMPEG_FLAVOR": "minimal"},
            ),
        ):
            with self.subTest(image=image):
                proc = self.run_script(image, **env)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertIn("(slim variant)", proc.stdout)
                self.assertIn("PASS: No uv in the runtime image", proc.stdout)
                self.assertIn("PASS: Has prompt optimization packages", proc.stdout)
                self.assertNotIn("Has uv", proc.stdout)

    def test_a_slim_tag_without_prompt_opt_fails(self):
        proc = self.run_script(
            "futureagi/future-agi:v2.0.0-slim",
            version="v2.0.0",
            MISSING_PROMPT_OPT="yes",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("FAIL: Has prompt optimization packages", proc.stdout)

    def test_a_slim_image_checked_as_standard_fails(self):
        proc = self.run_script(
            "futureagi/future-agi:v2.0.0-slim",
            OSS_VARIANT="standard",
            EXPECTED_FFMPEG_FLAVOR="minimal",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL: Has uv", proc.stdout)

    def test_an_unknown_variant_is_a_usage_error(self):
        proc = self.run_script("futureagi/future-agi:v2.0.0", OSS_VARIANT="lean")
        self.assertEqual(proc.returncode, 2)

    def test_wrong_flavor_fails_even_when_binaries_agree_with_each_other(self):
        proc = self.run_script(
            "futureagi/future-agi:v2.0.0", version="v2.0.0", FAKE_BIN="/usr/bin"
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            "FAIL: Active ffmpeg and ffprobe match expected minimal", proc.stdout
        )

    def test_digest_requires_independent_variant_and_flavor(self):
        image = "futureagi/future-agi@sha256:" + "0" * 64
        self.assertEqual(self.run_script(image).returncode, 2)
        proc = self.run_script(
            image,
            OSS_VARIANT="slim",
            EXPECTED_FFMPEG_FLAVOR="minimal",
            FAKE_VARIANT="slim",
            FAKE_BIN="/usr/local/bin",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("PASS: No uv", proc.stdout)

    def test_version_label_is_optional_but_must_match_when_present(self):
        for env, expected in (
            ({}, 0),
            ({"FAKE_LABEL": "v2.0.0"}, 0),
            ({"FAKE_LABEL": "v9.9.9"}, 1),
            ({"FAKE_LABEL": ""}, 1),
            ({"FAKE_LABEL": "v2.0.0\n"}, 1),
            ({"FAKE_LABEL": "v2.0.0\n\n"}, 1),
        ):
            with self.subTest(env=env):
                proc = self.run_script(
                    "futureagi/future-agi:v2.0.0", version="v2.0.0", **env
                )
                self.assertEqual(proc.returncode, expected, proc.stdout)
                outcome = "FAIL" if expected else "PASS"
                self.assertIn(
                    f"{outcome}: Version label matches requested build", proc.stdout
                )
                self.assertIn(
                    "PASS: Runtime version matches requested build", proc.stdout
                )

    def test_mismatched_service_version_fails(self):
        proc = self.run_script(
            "futureagi/future-agi:v2.0.0", version="v2.0.0", FAKE_VERSION="dev"
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL: Runtime version", proc.stdout)


VERIFY_BINARIES = ROOT / "deploy" / "standalone" / "bin" / "verify-binaries"
BUNDLED_BINARIES = (
    "fi-collector",
    "agentcc-gateway",
    "temporal",
    "versitygw",
    "redis-server",
    "nginx",
    "supervisord",
)


STARTS = b"#!/bin/sh\nexit 0\n"  # a binary that starts


def elf_header(machine: int) -> bytes:
    """The first 20 bytes of an ELF file for `machine` (e_machine)."""
    return b"\x7fELF" + bytes(14) + machine.to_bytes(2, "little")


class StandaloneVerifyBinaries(unittest.TestCase):
    """deploy/standalone/bin/verify-binaries, which standalone-ci.yml and
    release-images.yml run inside futureagi/standalone, on an x86_64 host
    with fake binaries."""

    def run_script(self, binaries: dict[str, bytes]) -> tuple[object, str]:
        """binaries: name -> file content. Returns the exit code and stdout."""
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in binaries.items():
                path = Path(tmp) / name
                path.write_bytes(content)
                path.chmod(0o755)
            modules = {
                name: types.ModuleType(name)
                for name in ("channels_redis", "falcon", "gunicorn")
            }
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"PATH": tmp}),
                mock.patch.dict(sys.modules, modules),
                mock.patch("platform.machine", return_value="x86_64"),
                contextlib.redirect_stdout(out),
                self.assertRaises(SystemExit) as exited,
            ):
                runpy.run_path(str(VERIFY_BINARIES), run_name="__main__")
            return exited.exception.code, out.getvalue()

    def test_binaries_that_start_pass(self):
        code, out = self.run_script(dict.fromkeys(BUNDLED_BINARIES, STARTS))
        self.assertIsNone(code)
        self.assertEqual(out.count("ok  "), len(BUNDLED_BINARIES))

    def test_a_missing_foreign_or_broken_binary_fails(self):
        binaries = dict.fromkeys(BUNDLED_BINARIES, STARTS)
        del binaries["nginx"]
        binaries["versitygw"] = elf_header(0xB7)  # aarch64 on an x86_64 host
        binaries["temporal"] = elf_header(0x3E)  # right machine, cannot exec
        code, out = self.run_script(binaries)
        failures = code.splitlines()
        self.assertEqual(len(failures), 3, code)
        self.assertIn("nginx: not on PATH", failures)
        self.assertIn("versitygw: built for another architecture", failures)
        self.assertTrue(any(line.startswith("temporal: ") for line in failures))
        self.assertEqual(out.count("ok  "), len(BUNDLED_BINARIES) - 3)

    def test_standalone_ci_and_the_release_run_the_one_script(self):
        self.assertTrue(os.access(VERIFY_BINARIES, os.X_OK))
        ci = (WORKFLOWS / "standalone-ci.yml").read_text(encoding="utf-8")
        release = (WORKFLOWS / "release-images.yml").read_text(encoding="utf-8")
        self.assertIn(
            "--entrypoint /opt/futureagi/bin/verify-binaries"
            ' "$REGISTRY/futureagi/standalone:ci"',
            ci,
        )
        self.assertIn("verify-command: /opt/futureagi/bin/verify-binaries", release)
        for workflow in (ci, release):
            self.assertNotIn("0x3E", workflow)  # no inline copy of the script


BASE_PIN = ROOT / "scripts" / "code-executor-base-pin.sh"


class CodeExecutorBasePin(unittest.TestCase):
    """scripts/code-executor-base-pin.sh, the one parse of the base tag
    futureagi/code-executor/Dockerfile pins (backend-ci.yml, release-images.yml)."""

    def pin(
        self, arg_line: str | None = None, flags: tuple[str, ...] = ()
    ) -> subprocess.CompletedProcess:
        args = ["bash", str(BASE_PIN), *flags]
        with tempfile.TemporaryDirectory() as tmp:
            if arg_line is not None:
                dockerfile = Path(tmp) / "Dockerfile"
                dockerfile.write_text(
                    "# ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:v0.0.1\n"
                    f"{arg_line}\nFROM ${{CODE_EXECUTOR_BASE}}\n",
                    encoding="utf-8",
                )
                args.append(str(dockerfile))
            return subprocess.run(
                args, cwd=ROOT, capture_output=True, text=True, check=False
            )

    def test_the_committed_pin_is_a_version_tag(self):
        proc = self.pin()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        dockerfile = (ROOT / "futureagi" / "code-executor" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            f"ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:{proc.stdout.strip()}",
            dockerfile,
        )

    def test_prints_the_version_of_an_immutable_pin(self):
        digest = "@sha256:" + "a" * 64
        for ref, version in (
            ("futureagi/code-executor-base:v1.2.3", "v1.2.3"),
            (f"futureagi/code-executor-base:v1.2.3{digest}", "v1.2.3"),
            ("futureagi/code-executor-base:v1.2.3-rc.1", "v1.2.3-rc.1"),
        ):
            with self.subTest(ref=ref):
                proc = self.pin(f"  ARG CODE_EXECUTOR_BASE={ref}")
                self.assertEqual((proc.returncode, proc.stdout), (0, f"{version}\n"))

    def test_digest_prints_the_pinned_digest_or_an_empty_line(self):
        # backend-ci.yml passes it to scripts/code-executor-base-pin-check.py,
        # which requires a pinned digest to be the index the tag resolves to.
        digest = "sha256:" + "a" * 64
        for ref, printed in (
            ("futureagi/code-executor-base:v1.2.3", ""),
            (f"futureagi/code-executor-base:v1.2.3@{digest}", digest),
            (f"futureagi/code-executor-base:v1.2.3-rc.1@{digest}", digest),
        ):
            with self.subTest(ref=ref):
                proc = self.pin(f"ARG CODE_EXECUTOR_BASE={ref}", ("--digest",))
                self.assertEqual((proc.returncode, proc.stdout), (0, f"{printed}\n"))
        proc = self.pin(
            "ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:latest", ("--digest",)
        )
        self.assertEqual((proc.returncode, proc.stdout), (1, ""))
        self.assertIn("::error file=", proc.stderr)

    def test_anything_else_fails_with_an_annotation(self):
        for line in (
            "ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:latest",
            "ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:v1.2",
            "ARG CODE_EXECUTOR_BASE=someone/code-executor-base:v1.2.3",
            "ARG CODE_EXECUTOR_BASE",
            "ARG OTHER=futureagi/code-executor-base:v1.2.3",
        ):
            with self.subTest(line=line):
                proc = self.pin(line)
                self.assertEqual((proc.returncode, proc.stdout), (1, ""))
                self.assertIn("::error file=", proc.stderr)
                self.assertIn("pin ARG CODE_EXECUTOR_BASE=", proc.stderr)

    def test_backend_ci_and_the_release_run_the_one_script(self):
        for name in ("backend-ci.yml", "release-images.yml"):
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding="utf-8")
                self.assertIn("=$(scripts/code-executor-base-pin.sh)", text)
                self.assertNotIn("CODE_EXECUTOR_BASE=([^[:space:]]+)", text)


# ---------------------------------------------------------------------------
# Health probes against a local server
# ---------------------------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    hosts: list[str] = []

    def do_GET(self):  # noqa: N802 (http.server API)
        _Handler.hosts.append(self.headers.get("Host", ""))
        status = 200 if self.path in ("/health/", "/healthz", "/ok") else 503
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class _Server:
    def __enter__(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        _Handler.hosts = []
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class _TLSServer(_Server):
    """_Server behind TLS, with a throwaway self-signed certificate."""

    def __init__(self, certfile: str, keyfile: str):
        self.certfile, self.keyfile = certfile, keyfile

    def __enter__(self):
        import ssl

        super().__enter__()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certfile, self.keyfile)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        return self


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _load_backend_probe():
    spec = importlib.util.spec_from_file_location(
        "futureagi_healthcheck", ROOT / "futureagi" / "docker" / "healthcheck.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackendHealthcheck(unittest.TestCase):
    def setUp(self):
        self.probe = _load_backend_probe()
        clean = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "SERVICE_TYPE",
                "ENABLE_HTTP",
                "ENABLE_GRPC",
                "HEALTHCHECK_URL",
                "ALLOWED_HOSTS",
            }
        }
        # A proxy must never see the probe.
        clean.update(HTTP_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9")
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_role(self, server_port: int, pid1_is_entrypoint: bool = True, **env) -> int:
        os.environ.update(env)
        with (
            mock.patch.object(
                self.probe, "_pid1_runs_entrypoint", return_value=pid1_is_entrypoint
            ),
            mock.patch.object(self.probe, "HTTP_PORT", server_port),
            mock.patch.object(self.probe, "GRPC_PORT", server_port),
            mock.patch.object(self.probe, "FLOWER_PORT", server_port),
        ):
            return self.probe.main([])

    def test_the_api_role_probes_health(self):
        with _Server() as server:
            self.assertEqual(self.run_role(server.port), 0)
            self.assertEqual(
                self.run_role(server.port, SERVICE_TYPE="backend", ENABLE_HTTP="true"),
                0,
            )
        self.assertEqual(self.run_role(_closed_port()), 1)

    def test_grpc_only_and_flower_roles_probe_their_port(self):
        with _Server() as server:
            self.assertEqual(self.run_role(server.port, ENABLE_HTTP="false"), 0)
            self.assertEqual(self.run_role(server.port, SERVICE_TYPE="flower"), 0)
            self.assertEqual(self.run_role(server.port, SERVICE_TYPE="grpc"), 0)
        self.assertEqual(self.run_role(_closed_port(), ENABLE_HTTP="false"), 1)

    def test_roles_without_a_listener_are_healthy(self):
        port = _closed_port()
        for role in ("temporal-worker", "worker", "beat", "bootstrap"):
            with self.subTest(role=role):
                self.assertEqual(self.run_role(port, SERVICE_TYPE=role), 0)
        self.assertEqual(
            self.run_role(
                port, SERVICE_TYPE="backend", ENABLE_HTTP="false", ENABLE_GRPC="false"
            ),
            0,
        )
        # `entrypoint: python -m ...` replaces entrypoint.sh: nothing to probe.
        self.assertEqual(
            self.run_role(
                port, pid1_is_entrypoint=False, ENABLE_HTTP="true", ENABLE_GRPC="true"
            ),
            0,
        )

    def test_urls_must_all_answer_2xx(self):
        with _Server() as server:
            base = f"http://127.0.0.1:{server.port}"
            self.assertEqual(self.probe.main([f"{base}/ok", f"{base}/healthz"]), 0)
            self.assertEqual(self.probe.main([f"{base}/ok", f"{base}/bad"]), 1)
            os.environ["HEALTHCHECK_URL"] = f"{base}/ok, {base}/healthz"
            self.assertEqual(self.probe.main([]), 0)
            os.environ["HEALTHCHECK_URL"] = f"{base}/bad"
            self.assertEqual(self.probe.main([]), 1)

    def test_host_header_is_an_allowed_host(self):
        with _Server() as server:
            os.environ["ALLOWED_HOSTS"] = "*, .example.com,api.example.com"
            self.assertEqual(self.probe.main([f"http://127.0.0.1:{server.port}/ok"]), 0)
            self.assertEqual(_Handler.hosts[-1], "example.com")
            os.environ["ALLOWED_HOSTS"] = "*"
            self.assertEqual(self.probe.main([f"http://127.0.0.1:{server.port}/ok"]), 0)
            self.assertEqual(_Handler.hosts[-1], f"127.0.0.1:{server.port}")

    def test_pid1_detection_reads_proc(self):
        real_open = open

        def fake_open(path, *args, fake, **kwargs):
            return real_open(
                fake if path == "/proc/1/cmdline" else path, *args, **kwargs
            )

        with tempfile.NamedTemporaryFile("wb") as cmdline:
            for argv, expected in (
                (b"bash\0/app/backend/entrypoint.sh\0", True),
                (b"/sbin/docker-init\0--\0bash\0./entrypoint.sh\0", True),
                (b"python\0-m\0tracer.services.clickhouse.oss_cdc_install\0", False),
            ):
                cmdline.seek(0)
                cmdline.truncate()
                cmdline.write(argv)
                cmdline.flush()
                opener = functools.partial(fake_open, fake=cmdline.name)
                with mock.patch("builtins.open", opener):
                    self.assertEqual(self.probe._pid1_runs_entrypoint(), expected, argv)


@unittest.skipUnless(shutil.which("go"), "Go toolchain unavailable")
class GoProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        source = Path(cls.tmp.name) / "main.go"
        source.write_text(
            probe_source(ROOT / "fi-collector" / "Dockerfile"), encoding="utf-8"
        )
        cls.binary = Path(cls.tmp.name) / "healthcheck"
        # As in the Dockerfiles: one file, standard library only, no go.mod.
        env = {
            k: v for k, v in os.environ.items() if k not in {"GOFLAGS", "GO111MODULE"}
        }
        env["CGO_ENABLED"] = "0"
        subprocess.run(
            ["go", "vet", str(source)],
            check=True,
            cwd=cls.tmp.name,
            env=env,
            capture_output=True,
        )
        subprocess.run(
            ["go", "build", "-o", str(cls.binary), str(source)],
            check=True,
            cwd=cls.tmp.name,
            env=env,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_probe(self, *args: str, **env) -> int:
        environment = {k: v for k, v in os.environ.items() if k != "HEALTHCHECK_URL"}
        environment.update(env)
        return subprocess.run(
            [str(self.binary), *args], env=environment, capture_output=True, timeout=30
        ).returncode

    def test_2xx_is_healthy_anything_else_is_not(self):
        with _Server() as server:
            base = f"http://127.0.0.1:{server.port}"
            self.assertEqual(self.run_probe(f"{base}/healthz"), 0)
            self.assertEqual(self.run_probe(f"{base}/bad"), 1)
            self.assertEqual(self.run_probe(HEALTHCHECK_URL=f"{base}/healthz"), 0)
        self.assertEqual(
            self.run_probe(f"http://127.0.0.1:{_closed_port()}/healthz"), 1
        )
        self.assertEqual(self.run_probe(), 1)  # no URL: usage error

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_https_2xx_is_healthy_without_verifying_the_certificate(self):
        # A self-signed certificate for another name: the probe checks the
        # container's own listener is up, not who it is.
        cert, key = Path(self.tmp.name) / "tls.crt", Path(self.tmp.name) / "tls.key"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:P-256", "-nodes", "-days", "1", "-subj",
             "/CN=gateway.example", "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )  # fmt: skip
        with _TLSServer(str(cert), str(key)) as server:
            base = f"https://127.0.0.1:{server.port}"
            self.assertEqual(self.run_probe(f"{base}/healthz"), 0)
            self.assertEqual(self.run_probe(f"{base}/bad"), 1)
            self.assertEqual(self.run_probe(HEALTHCHECK_URL=f"{base}/healthz"), 0)
        with _Server() as server:
            # TLS against a plain HTTP listener fails the handshake.
            self.assertEqual(
                self.run_probe(f"https://127.0.0.1:{server.port}/healthz"), 1
            )
        self.assertEqual(self.run_probe(f"ftp://127.0.0.1:{_closed_port()}/"), 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc")
    def test_pid1_mismatch_skips_the_probe(self):
        # PID 1 here is the init of the test machine, never fi-collector.
        self.assertEqual(
            self.run_probe(
                "-pid1", "fi-collector", f"http://127.0.0.1:{_closed_port()}/healthz"
            ),
            0,
        )


# ---------------------------------------------------------------------------
# The UI's nginx security headers and caching (frontend image, Standalone, Helm)
# ---------------------------------------------------------------------------

SECURITY_HEADERS = ROOT / "frontend" / "security-headers.conf"
CHART_UI_CONFIGMAP = "deploy/helm/futureagi/templates/frontend/configmap.yaml"
# Each nginx config of the UI -> where it includes the headers from.
UI_NGINX_CONFIGS = {
    "frontend/nginx.conf": "/etc/nginx/security-headers.conf",
    "deploy/standalone/nginx.conf": "/etc/nginx/security-headers.conf",
    CHART_UI_CONFIGMAP: "/etc/nginx/futureagi/security-headers.conf",
}


def nginx_config(name: str) -> str:
    """The UI nginx config at ROOT / name, comments removed."""
    return "\n".join(
        line.split("#", 1)[0]
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines()
    )


def nginx_blocks(text: str, keyword: str) -> list[str]:
    """The body of every `<keyword> ... { ... }` block, nested braces included."""
    bodies = []
    for match in re.finditer(rf"(?m)^\s*{keyword}\b[^{{;]*\{{", text):
        depth, start = 1, match.end()
        for index in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[index], 0)
            if depth == 0:
                bodies.append(text[start:index])
                break
    return bodies


def _der(tag: int, content: bytes) -> bytes:
    size = len(content)
    if size < 128:
        return bytes([tag, size]) + content
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(length)]) + length + content


def synthetic_certificate(not_after: str, *, name_padding: int = 0) -> str:
    """A PEM certificate with that notAfter and a dummy signature.

    The entrypoint reads only Validity.notAfter; nginx verifies the rest.
    notAfter is a UTCTime (YYMMDDHHMMSSZ) or GeneralizedTime (YYYYMMDDHHMMSSZ).
    name_padding makes the subject long enough for long-form DER lengths.
    """
    import base64
    import textwrap

    oid_ecdsa_sha256 = _der(0x06, bytes.fromhex("2a8648ce3d040302"))
    name = _der(
        0x30,
        _der(
            0x31,
            _der(
                0x30,
                _der(0x06, b"\x55\x04\x03") + _der(0x0C, b"x" * (1 + name_padding)),
            ),
        ),
    )
    time_tag = 0x17 if len(not_after) == 13 else 0x18
    tbs = _der(
        0x30,
        _der(0xA0, _der(0x02, b"\x02"))
        + _der(0x02, b"\x01")
        + _der(0x30, oid_ecdsa_sha256)
        + name
        + _der(0x30, _der(0x17, b"000101000000Z") + _der(time_tag, not_after.encode()))
        + name
        + _der(0x30, b""),
    )
    der = _der(0x30, tbs + _der(0x30, oid_ecdsa_sha256) + _der(0x03, b"\x00" * 65))
    body = "\n".join(textwrap.wrap(base64.b64encode(der).decode(), 64))
    return f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n"


VALID_CERT = synthetic_certificate("21000101000000Z")
EXPIRED_CERT = synthetic_certificate("991231235959Z")


class FrontendEntrypoint(unittest.TestCase):
    """Validate listener selection without requiring Docker or real certificates."""

    def run_entrypoint(self, **settings):
        with tempfile.TemporaryDirectory() as directory:
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("FRONTEND_")
            }
            env["CONFIG_PATH"] = str(Path(directory) / "config.js")
            env.update(settings)
            # The entrypoint writes a fixed path; never read a previous run's file.
            listen = Path("/tmp/futureagi-nginx/listen.conf")
            listen.unlink(missing_ok=True)
            result = subprocess.run(
                ["sh", str(ROOT / "frontend/docker-entrypoint.sh"), "true"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            content = listen.read_text() if result.returncode == 0 else ""
            return result, content

    def tls_files(self, directory, cert=VALID_CERT):
        cert_file = Path(directory) / "cert.pem"
        key_file = Path(directory) / "key.pem"
        cert_file.write_text(cert)
        key_file.write_text("synthetic placeholder key")
        return {
            "FRONTEND_TLS_ENABLED": "true",
            "FRONTEND_TLS_CERT_FILE": str(cert_file),
            "FRONTEND_TLS_KEY_FILE": str(key_file),
        }

    def port_start(self, directory, value):
        """PATH with a `cat` that reads this ip_unprivileged_port_start."""
        cat = Path(directory) / "cat"
        cat.write_text(
            '#!/bin/sh\n[ "$1" = /proc/sys/net/ipv4/ip_unprivileged_port_start ] '
            f'|| exec /bin/cat "$@"\n{value}\n'
        )
        cat.chmod(0o755)
        return {"PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}

    def test_default_listener_is_http_only(self):
        # Low ports need root (Linux's default), or the runtime does not say.
        for value in ("echo 1024", "exit 1"):
            with (
                self.subTest(value=value),
                tempfile.TemporaryDirectory() as directory,
            ):
                result, listen = self.run_entrypoint(
                    **self.port_start(directory, value)
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(listen, "listen 8080;\nlisten [::]:8080;\n")

    def test_answers_on_port_80_too_where_any_uid_may_bind_it(self):
        """Compose files up to v1.68 publish container port 80."""
        with tempfile.TemporaryDirectory() as directory:
            docker = self.port_start(directory, "echo 0")
            tls = self.tls_files(directory)
            both = "listen 8080;\nlisten [::]:8080;\nlisten 80;\nlisten [::]:80;\n"
            result, listen = self.run_entrypoint(**docker)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(listen, both)
            result, listen = self.run_entrypoint(**docker, **tls)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(listen.startswith(both + "listen 8443 ssl;\n"), listen)
            # Never twice, never plain HTTP on the TLS port or with HTTP off.
            for settings, port_80 in (
                ({"FRONTEND_HTTP_PORT": "80"}, ["listen 80;"]),
                ({"FRONTEND_HTTP_PORT": "080"}, ["listen 080;"]),
                ({**tls, "FRONTEND_TLS_PORT": "80"}, ["listen 80 ssl;"]),
                ({**tls, "FRONTEND_HTTP_ENABLED": "false"}, []),
            ):
                with self.subTest(settings=settings):
                    result, listen = self.run_entrypoint(**docker, **settings)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        re.findall(r"(?m)^listen 0*80\b.*$", listen), port_80
                    )

    def test_the_ports_of_an_older_override_are_a_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            tls = self.tls_files(directory)
            result, listen = self.run_entrypoint(
                **tls, FRONTEND_HTTP_PORT="80", FRONTEND_TLS_PORT="443"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("listen 443 ssl;", listen)
            self.assertIn("warning: FRONTEND_HTTP_PORT is 80, but", result.stderr)
            self.assertIn("warning: FRONTEND_TLS_PORT is 443, but", result.stderr)
            result, _ = self.run_entrypoint(**tls)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("_PORT is", result.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_a_key_the_image_user_cannot_read_says_who_must_own_it(self):
        with tempfile.TemporaryDirectory() as directory:
            tls = self.tls_files(directory)
            key = Path(tls["FRONTEND_TLS_KEY_FILE"])
            key.chmod(0)
            result, _ = self.run_entrypoint(**tls)
            self.assertEqual(result.returncode, 1)
            self.assertIn(
                f"[entrypoint] TLS file missing, empty or unreadable: {key}\n"
                f"[entrypoint] this image runs as uid {os.geteuid()}, no longer as root: "
                f"on the host, make the file mounted at {key} readable to that uid",
                result.stderr,
            )
            key.unlink()
            result, _ = self.run_entrypoint(**tls)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("chown", result.stderr)

    def test_config_js_writes_and_escapes_ui_feature_flags(self):
        def generate(**settings):
            with tempfile.TemporaryDirectory() as directory:
                config_path = Path(directory) / "config.js"
                env = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith(("FRONTEND_", "VITE_"))
                }
                env["CONFIG_PATH"] = str(config_path)
                env["FRONTEND_CONFIG_ONLY"] = "true"
                env.update(settings)
                result = subprocess.run(
                    ["sh", str(ROOT / "frontend/docker-entrypoint.sh"), "true"],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return config_path.read_text(encoding="utf-8")

        default_config = generate()
        self.assertIn('  VITE_INSIGHTS_HUB: "",\n', default_config)
        self.assertIn('  VITE_TOPICS_TAB: "",\n', default_config)
        self.assertIn('  VITE_TOPICS_EXPLORE: "",\n', default_config)
        self.assertIn('  VITE_WHY_EXPLAINER: "",\n', default_config)
        self.assertIn('  VITE_SKILL_TRACES: "",\n', default_config)

        enabled_config = generate(
            VITE_INSIGHTS_HUB="on",
            VITE_TOPICS_TAB="on",
            VITE_TOPICS_EXPLORE="on",
            VITE_WHY_EXPLAINER="on",
            VITE_SKILL_TRACES="true",
        )
        self.assertIn('  VITE_INSIGHTS_HUB: "on",\n', enabled_config)
        self.assertIn('  VITE_TOPICS_TAB: "on",\n', enabled_config)
        self.assertIn('  VITE_TOPICS_EXPLORE: "on",\n', enabled_config)
        self.assertIn('  VITE_WHY_EXPLAINER: "on",\n', enabled_config)
        self.assertIn('  VITE_SKILL_TRACES: "true",\n', enabled_config)

        tricky_hub = 'on";window.__pwned=1;//\\tail'
        tricky_skills = 'true\\"\\\\end'
        escaped_config = generate(
            VITE_INSIGHTS_HUB=tricky_hub,
            VITE_TOPICS_TAB=tricky_hub,
            VITE_TOPICS_EXPLORE=tricky_skills,
            VITE_WHY_EXPLAINER=tricky_hub,
            VITE_SKILL_TRACES=tricky_skills,
        )
        self.assertIn(
            '  VITE_INSIGHTS_HUB: "on\\";window.__pwned=1;//\\\\tail",\n',
            escaped_config,
        )
        self.assertIn(
            '  VITE_TOPICS_TAB: "on\\";window.__pwned=1;//\\\\tail",\n',
            escaped_config,
        )
        self.assertIn(
            '  VITE_WHY_EXPLAINER: "on\\";window.__pwned=1;//\\\\tail",\n',
            escaped_config,
        )
        self.assertIn(
            '  VITE_SKILL_TRACES: "true\\\\\\"\\\\\\\\end",\n',
            escaped_config,
        )
        self.assertIn(
            '  VITE_TOPICS_EXPLORE: "true\\\\\\"\\\\\\\\end",\n',
            escaped_config,
        )
        if shutil.which("node"):
            node_script = (
                "const vm = require('node:vm'); "
                "const fs = require('node:fs'); "
                "const sandbox = { window: {} }; "
                "vm.runInNewContext(fs.readFileSync(0, 'utf8'), sandbox); "
                "process.stdout.write(JSON.stringify(sandbox.window.__FUTURE_AGI_CONFIG__));"
            )
            parsed = subprocess.run(
                ["node", "-e", node_script],
                input=escaped_config,
                text=True,
                capture_output=True,
                check=True,
            )
            values = json.loads(parsed.stdout)
            self.assertEqual(values["VITE_INSIGHTS_HUB"], tricky_hub)
            self.assertEqual(values["VITE_SKILL_TRACES"], tricky_skills)
            self.assertEqual(values["VITE_TOPICS_TAB"], tricky_hub)
            self.assertEqual(values["VITE_TOPICS_EXPLORE"], tricky_skills)
            self.assertEqual(values["VITE_WHY_EXPLAINER"], tricky_hub)

    def test_requires_at_least_one_listener_and_tls_files(self):
        result, _ = self.run_entrypoint(
            FRONTEND_HTTP_ENABLED="false", FRONTEND_TLS_ENABLED="false"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "[entrypoint] HTTP and TLS cannot both be disabled", result.stderr
        )
        result, _ = self.run_entrypoint(
            FRONTEND_TLS_ENABLED="true", FRONTEND_TLS_CERT_FILE="/missing/cert"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("[entrypoint] TLS file missing", result.stderr)
        with tempfile.TemporaryDirectory() as directory:
            tls = self.tls_files(directory)
            Path(tls["FRONTEND_TLS_CERT_FILE"]).write_text("")
            result, _ = self.run_entrypoint(**tls)
            self.assertEqual(result.returncode, 1)
            self.assertIn(
                "[entrypoint] TLS file missing, empty or unreadable", result.stderr
            )

    def test_refuses_out_of_range_numbers_busybox_cannot_compare(self):
        with tempfile.TemporaryDirectory() as directory:
            tls = self.tls_files(directory)
            for setting, value in (
                ("FRONTEND_TLS_RELOAD_INTERVAL", "9" * 30),
                ("FRONTEND_TLS_RELOAD_INTERVAL", "61"),
                ("FRONTEND_TLS_RELOAD_INTERVAL", "0"),
                ("FRONTEND_TLS_PORT", "9" * 30),
                ("FRONTEND_HTTP_PORT", "65536"),
            ):
                with self.subTest(setting=setting, value=value):
                    result, _ = self.run_entrypoint(**tls, **{setting: value})
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(setting, result.stderr)

    def test_tls_only_generates_expected_nginx_directives(self):
        with tempfile.TemporaryDirectory() as directory:
            result, listen = self.run_entrypoint(
                **self.tls_files(directory),
                FRONTEND_HTTP_ENABLED="false",
                FRONTEND_TLS_PORT="8443",
                FRONTEND_TLS_RELOAD_INTERVAL="1",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("listen 8080;", listen)
            self.assertIn("listen 8443 ssl;", listen)
            self.assertIn("listen [::]:8443 ssl;", listen)
            self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", listen)
            self.assertIn("ssl_session_tickets off;", listen)

    def test_refuses_an_expired_or_unreadable_certificate_at_startup(self):
        """The gateway refuses an expired leaf; so does the dashboard."""
        refused = {
            "UTCTime in the past": (EXPIRED_CERT, "expired at 1999-12-31T23:59:59Z"),
            "UTCTime before 2050": (
                synthetic_certificate("200101000000Z"),
                "expired at 2020-01-01T00:00:00Z",
            ),
            "GeneralizedTime in the past": (
                synthetic_certificate("20200101000000Z"),
                "expired at 2020-01-01T00:00:00Z",
            ),
            "expired leaf before a valid CA": (
                EXPIRED_CERT + VALID_CERT,
                "expired at 1999-12-31T23:59:59Z",
            ),
            "not a certificate": ("synthetic placeholder cert", "cannot read"),
            "a key, not a certificate": (
                "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
                "cannot read",
            ),
            "truncated": (
                VALID_CERT[:120] + "\n-----END CERTIFICATE-----\n",
                "cannot read",
            ),
            "fractional seconds": (
                synthetic_certificate("21000101000000.5Z"),
                "cannot read",
            ),
        }
        accepted = {
            "UTCTime before 2050": synthetic_certificate("491231235959Z"),
            "GeneralizedTime": VALID_CERT,
            "long-form DER lengths": synthetic_certificate(
                "21000101000000Z", name_padding=400
            ),
            "chain, CRLF, text before the PEM": "Certificate:\r\n    synthetic\r\n"
            + (VALID_CERT + EXPIRED_CERT).replace("\n", "\r\n"),
        }
        with tempfile.TemporaryDirectory() as directory:
            for case, (cert, message) in refused.items():
                with self.subTest(refused=case):
                    tls = self.tls_files(directory, cert)
                    result, _ = self.run_entrypoint(**tls)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("[entrypoint] ", result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertIn(tls["FRONTEND_TLS_CERT_FILE"], result.stderr)
            for case, cert in accepted.items():
                with self.subTest(accepted=case):
                    result, listen = self.run_entrypoint(
                        **self.tls_files(directory, cert)
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("ssl_certificate ", listen)

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_accepts_certificates_openssl_issues(self):
        with tempfile.TemporaryDirectory() as directory:
            for kind, days, extra in (
                ("rsa:2048", "30", "/O=" + "o" * 60 + "/OU=" + "u" * 60),
                ("ec", "36500", ""),  # notAfter after 2049: GeneralizedTime
            ):
                with self.subTest(kind=kind):
                    cert = Path(directory) / "openssl.crt"
                    subprocess.run(
                        ["openssl", "req", "-x509", "-newkey", kind, "-nodes"]
                        + (
                            ["-pkeyopt", "ec_paramgen_curve:P-256"]
                            if kind == "ec"
                            else []
                        )
                        + ["-keyout", str(Path(directory) / "openssl.key")]
                        + ["-out", str(cert), "-days", days]
                        + ["-subj", "/CN=localhost" + extra],
                        check=True,
                        capture_output=True,
                    )
                    result, _ = self.run_entrypoint(
                        **self.tls_files(directory, cert.read_text())
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_watcher_signals_nginx_only_for_a_servable_certificate(self):
        """The hot-reload loop: HUP on a new certificate, none on an expired or
        missing one, against a stand-in nginx that records the signals."""
        import time

        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            hups = Path(directory) / "hups"
            stderr_path = Path(directory) / "stderr"
            nginx = bin_dir / "nginx"
            nginx.write_text(
                "#!/bin/sh\n"
                "trap 'echo hup >> \"$HUP_LOG\"' HUP\n"
                "trap 'exit 0' TERM\n"
                "while :; do sleep 1 & wait $! || :; done\n"
            )
            nginx.chmod(0o755)
            tls = self.tls_files(directory)
            cert = Path(tls["FRONTEND_TLS_CERT_FILE"])
            key = Path(tls["FRONTEND_TLS_KEY_FILE"])
            env = {
                key_: value
                for key_, value in os.environ.items()
                if not key_.startswith("FRONTEND_")
            }
            env.update(
                tls,
                FRONTEND_TLS_RELOAD_INTERVAL="1",
                CONFIG_PATH=str(Path(directory) / "config.js"),
                HUP_LOG=str(hups),
                PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
            )

            def count():
                return hups.read_text().count("hup") if hups.exists() else 0

            def wait_for(predicate, seconds=8):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    if predicate():
                        return True
                    time.sleep(0.1)
                return False

            with stderr_path.open("w") as stderr:
                process = subprocess.Popen(
                    ["sh", str(ROOT / "frontend/docker-entrypoint.sh"), "nginx"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    start_new_session=True,
                )
            try:
                time.sleep(1.5)
                self.assertEqual(count(), 0, "no change, no reload")
                cert.write_text(synthetic_certificate("20990101000000Z"))
                self.assertTrue(wait_for(lambda: count() == 1), stderr_path.read_text())
                cert.write_text(EXPIRED_CERT)
                self.assertTrue(
                    wait_for(lambda: "expired" in stderr_path.read_text()),
                    stderr_path.read_text(),
                )
                time.sleep(2.5)
                self.assertEqual(count(), 1, "an expired certificate is not loaded")
                log = stderr_path.read_text()
                self.assertEqual(
                    log.count("expired at 1999-12-31T23:59:59Z"), 1, "logged once"
                )
                self.assertIn("keeping current configuration", log)
                key.unlink()
                self.assertTrue(
                    wait_for(
                        lambda: (
                            "missing, empty or unreadable" in stderr_path.read_text()
                        )
                    )
                )
                key.write_text("synthetic placeholder key")
                cert.write_text(VALID_CERT)
                self.assertTrue(wait_for(lambda: count() == 2), stderr_path.read_text())
                self.assertIsNone(process.poll(), "the stand-in nginx keeps running")
            finally:
                os.killpg(process.pid, 15)
                process.wait(timeout=10)


class NginxSecurityHeaders(unittest.TestCase):
    """nginx drops the server-level add_header directives in a location that
    sets a header of its own, so each such location includes them again."""

    def test_every_location_with_headers_of_its_own_includes_them(self):
        for name, path in UI_NGINX_CONFIGS.items():
            with self.subTest(config=name):
                text = nginx_config(name)
                include = f"include {path};"
                (server,) = nginx_blocks(text, "server")
                self.assertIn(include, server.split("location", 1)[0])
                locations = nginx_blocks(server, "location")
                self.assertGreaterEqual(len(locations), 5)
                for body in locations:
                    if "add_header" in body:
                        self.assertIn(include, body)
                # One file holds them; no config spells a header out again.
                self.assertNotRegex(
                    text, r"add_header (X-Frame-Options|X-Content-Type-Options)"
                )

    def test_the_frontend_image_ships_them_and_standalone_copies_them_from_it(self):
        self.assertIn(
            ("COPY", "security-headers.conf /etc/nginx/security-headers.conf"),
            final_stage(ROOT / "frontend" / "Dockerfile"),
        )
        self.assertIn(
            (
                "COPY",
                "--from=frontend /etc/nginx/security-headers.conf"
                " /etc/nginx/security-headers.conf",
            ),
            final_stage(ROOT / "deploy" / "standalone" / "Dockerfile"),
        )
        self.assertFalse((ROOT / "deploy/standalone/security-headers.conf").exists())
        # The chart cannot read frontend/: it loads a copy that hack/check.sh
        # diffs against this file.
        configmap = (ROOT / CHART_UI_CONFIGMAP).read_text(encoding="utf-8")
        self.assertIn('.Files.Get "files/frontend/security-headers.conf"', configmap)

    def test_the_headers(self):
        directives = [
            line.strip()
            for line in SECURITY_HEADERS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        names = [
            match.group(1)
            if (match := re.fullmatch(r'add_header ([A-Za-z-]+) "[^"]+" always;', line))
            else line
            for line in directives
        ]
        self.assertEqual(
            names,
            [
                "X-Content-Type-Options",
                "X-Frame-Options",
                "Referrer-Policy",
                "Permissions-Policy",
                "Content-Security-Policy",
            ],
        )

    def test_content_security_policy_directives(self):
        text = SECURITY_HEADERS.read_text(encoding="utf-8")
        helm_text = (
            ROOT / "deploy/helm/futureagi/files/frontend/security-headers.conf"
        ).read_text(encoding="utf-8")
        self.assertEqual(text, helm_text)
        match = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', text)
        self.assertIsNotNone(match, "Content-Security-Policy header must be present")
        csp = match.group(1)
        for directive in (
            "default-src 'self'",
            "base-uri 'self'",
            "object-src 'none'",
            "frame-ancestors 'none'",
        ):
            self.assertIn(directive, csp)
        # Never permit arbitrary third-party script origins.
        script_src = re.search(r"script-src ([^;]+)", csp)
        self.assertIsNotNone(script_src)
        self.assertNotIn("https:", script_src.group(1).split())
        self.assertNotIn("*", script_src.group(1).split())


class NginxAccessLog(unittest.TestCase):
    """The frontend image logs request paths without their query string."""

    def test_the_frontend_image_logs_paths_without_query_or_referrer(self):
        text = nginx_config("frontend/nginx.conf")
        formats = dict(re.findall(r"log_format\s+(\S+)\s+((?:'[^']*'\s*)+);", text))
        servers = nginx_blocks(text, "server")
        self.assertEqual(len(servers), 1)
        used = re.findall(r"access_log\s+\S+\s+(\S+);", servers[0])
        self.assertTrue(used, "the server block names its access log format")
        forbidden = re.compile(
            r"\$(?:request|request_uri|args|query_string|http_referer|arg_\w+)\b"
        )
        for name in used:
            self.assertIn(name, formats)
            self.assertIsNone(forbidden.search(formats[name]), formats[name])
            self.assertIn("$futureagi_log_uri", formats[name])
        mapping = nginx_blocks(text, "map")
        self.assertEqual(len(mapping), 1)
        for page in (
            "verify",
            "invitation/accept",
            "invitation/accept-existing",
            "invitation/set-password",
        ):
            self.assertIn(page, mapping[0])
        self.assertIn("/shared/", mapping[0])
        self.assertIn("/review/", mapping[0])
        self.assertEqual(mapping[0].count('"$1:token"'), 4)
        self.assertIn("default $uri;", mapping[0])
        rules = re.findall(r'"~([^"]+)"\s+"\$1:token";', mapping[0])
        sample = "/auth/jwt/invitation/accept-existing/secret-invite-token"
        rewritten = next(
            (re.sub(pattern, r"\1:token", sample) for pattern in rules if re.search(pattern, sample)),
            sample,
        )
        self.assertEqual(rewritten, "/auth/jwt/invitation/accept-existing/:token")


class NginxCaching(unittest.TestCase):
    """Standalone and the chart restate frontend/nginx.conf's caching of the SPA
    by hand (deploy/standalone/nginx.conf: "Caching mirrors ...")."""

    maxDiff = None

    @staticmethod
    def caching(name: str) -> dict[str, list[str]]:
        """Each location's matcher -> its expires, Cache-Control and Pragma."""
        (server,) = nginx_blocks(nginx_config(name), "server")
        matchers = re.findall(r"(?m)^\s*location\b([^{;]*)\{", server)
        locations = nginx_blocks(server, "location")
        # Preserve zip(strict=True)'s guard on Python 3.9, where that keyword
        # does not exist; do not silently truncate a malformed parsed config.
        if len(matchers) != len(locations):
            raise ValueError("nginx location matchers and bodies differ in length")
        return {
            " ".join(matcher.split()): [
                " ".join(directive.split())
                for directive in re.findall(
                    r"(?m)^\s*((?:expires|add_header (?:Cache-Control|Pragma))\b[^;]*;)",
                    body,
                )
            ]
            for matcher, body in zip(matchers, locations)
        }

    def test_standalone_and_the_chart_cache_as_the_frontend_image_does(self):
        frontend = self.caching("frontend/nginx.conf")
        self.assertEqual(len(frontend), 5)
        self.assertTrue(all(frontend.values()))
        for name in ("deploy/standalone/nginx.conf", CHART_UI_CONFIGMAP):
            with self.subTest(config=name):
                copy = self.caching(name)
                self.assertEqual(
                    {matcher: copy.get(matcher) for matcher in frontend}, frontend
                )


# ---------------------------------------------------------------------------
# Workflows and docs
# ---------------------------------------------------------------------------


class Workflows(unittest.TestCase):
    def test_reusable_builds_pass_the_label_args(self):
        multiarch = (WORKFLOWS / "build-image-multiarch.yml").read_text(
            encoding="utf-8"
        )
        for arg, source in (
            ("VERSION", "version"),
            ("REVISION", "revision"),
            ("CREATED", "created"),
        ):
            self.assertIn(f"{arg}=${{{{ needs.prepare.outputs.{source} }}}}", multiarch)
        # Both architectures build the resolved commit, and the labels are checked.
        self.assertIn("ref: ${{ needs.prepare.outputs.revision }}", multiarch)
        self.assertIn("OCI labels (linux/${{ matrix.arch }})", multiarch)

        base = (WORKFLOWS / "base-image-publish.yml").read_text(encoding="utf-8")
        self.assertIn("VERSION=${{ inputs.version }}", base)
        self.assertIn("REVISION=${{ steps.source.outputs.revision }}", base)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_every_release_image_builds_through_the_multiarch_workflow(self):
        self.assertFalse((WORKFLOWS / "build-image.yml").exists())
        jobs = yaml_jobs(WORKFLOWS / "release-images.yml")
        # The Helm chart is no image: helm-release.yml publishes it once the
        # images it deploys are published.
        chart = jobs.pop("helm-chart")
        self.assertEqual(chart["uses"], "./.github/workflows/helm-release.yml")
        # Round 5 (T56): the signed update manifest bin/update reads is published
        # once the images it names are.
        manifest = jobs.pop("update-manifest")
        self.assertEqual(
            manifest["uses"], "./.github/workflows/release-update-manifest.yml"
        )
        # OME-1646: the release gate runs the full backend suite at the tag
        # (test_image_release_backend_gate.py); it builds no image.
        gate = jobs.pop("backend_tests")
        self.assertEqual(gate["uses"], "./.github/workflows/backend-ci.yml")
        for name, job in jobs.items():
            if "uses" in job:
                with self.subTest(job=name):
                    self.assertIn(
                        job["uses"],
                        {
                            "./.github/workflows/build-image-multiarch.yml",
                            "./.github/workflows/base-image-publish.yml",
                        },
                    )
        runner = jobs["simulation-runner"]
        self.assertEqual(
            runner["uses"], "./.github/workflows/build-image-multiarch.yml"
        )
        self.assertEqual(json.loads(runner["with"]["arches"]), ["amd64"])
        self.assertEqual(runner["permissions"]["packages"], "write")
        for workflow in WORKFLOWS.glob("*.y*ml"):
            with self.subTest(workflow=workflow.name):
                self.assertNotIn("build-image.yml", workflow.read_text("utf-8"))

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_images_ci_runs_these_tests_on_the_files_they_read(self):
        import yaml

        workflow = yaml.safe_load(
            (WORKFLOWS / "images-ci.yml").read_text(encoding="utf-8")
        )
        runs = "\n".join(
            step.get("run", "") for step in workflow["jobs"]["conventions"]["steps"]
        )
        for module in (
            "test_image_standards.py",
            "test_image_size_budget.py",
            "test_image_scan.py",
            "test_image_release_backend_gate.py",
        ):
            self.assertIn(f"-p '{module}'", runs)
        self.assertIn("PyYAML", runs)
        triggers = workflow[True]  # YAML 1.1 reads the `on` key as true
        paths = triggers["pull_request"]["paths"]
        self.assertEqual(triggers["push"]["paths"], paths)
        for path in (
            "frontend/Dockerfile",
            "frontend/security-headers.conf",
            "frontend/docker-entrypoint.sh",
            "frontend/frontend-healthcheck.sh",
            "deploy/standalone/bin/verify-binaries",
            "scripts/code-executor-base-pin.sh",
            "futureagi/requirements.txt",
            "deploy/images.toml",
            "deploy/release-statements.lock",
            "deploy/tests/fixtures/image-scan/release-statements.json",
            "scripts/image_scan.py",
            "scripts/docs_site.py",
            ".github/workflows/release-images.yml",
        ):
            with self.subTest(path=path):
                self.assertTrue(any(fnmatch.fnmatch(path, glob) for glob in paths))
        collector = (WORKFLOWS / "fi-collector-ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("test_image_", collector)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_release_images_report_every_built_image_without_enforcement(self):
        import yaml

        reusable_text = (WORKFLOWS / "build-image-multiarch.yml").read_text(
            encoding="utf-8"
        )
        reusable = yaml.safe_load(reusable_text)
        inputs = reusable[True]["workflow_call"]["inputs"]
        self.assertEqual(
            inputs["release-image-scan-enforce"],
            {"required": False, "type": "boolean", "default": False},
        )
        steps = reusable["jobs"]["build"]["steps"]
        names = [step.get("name", "") for step in steps]
        scan = names.index("Image scan (linux/${{ matrix.arch }})")
        self.assertGreater(
            scan, names.index("Verify the image on linux/${{ matrix.arch }}")
        )
        self.assertLess(scan, names.index("Export digest"))
        scan_step = steps[scan]
        self.assertIn(
            "--statements-lock deploy/release-statements.lock", scan_step["run"]
        )
        self.assertNotIn("deploy/vex/", scan_step["run"])
        self.assertEqual(
            scan_step["env"]["MODE"],
            "${{ inputs.release-image-scan-enforce && 'enforce' || 'report' }}",
        )
        # Report mode never fails the leg; enforce mode does.
        report_only = "${{ !inputs.release-image-scan-enforce }}"
        self.assertEqual(scan_step["continue-on-error"], report_only)
        self.assertEqual(scan_step["env"]["IMAGE_NAME"], "${{ inputs.image }}")
        for name in ("Check release statements pin", "Set up release statement tools"):
            with self.subTest(step=name):
                step = next(s for s in steps if s.get("name") == name)
                self.assertEqual(step["continue-on-error"], report_only)
        upload = next(s for s in steps if s.get("name") == "Upload image scan report")
        self.assertEqual(upload["with"]["retention-days"], 90)

        jobs = yaml_jobs(WORKFLOWS / "release-images.yml")
        callers = [
            name
            for name, job in jobs.items()
            if job.get("uses") == "./.github/workflows/build-image-multiarch.yml"
        ]
        self.assertEqual(
            sorted(callers),
            [
                "backend",
                "backend-slim",
                "build",
                "code-executor",
                "serving-gpu",
                "simulation-runner",
                "standalone",
            ],
        )
        for name in callers:
            with self.subTest(job=name):
                # Report mode for every image in this release.
                self.assertIs(jobs[name]["with"]["release-image-scan-enforce"], False)
        self.assertEqual(
            jobs["image-scan-report"]["needs"],
            [
                "guard",
                "approve",
                "backend_tests",
                "build",
                "serving-gpu",
                "code-executor-base",
                "code-executor",
                "backend",
                "backend-slim",
                "standalone",
                "simulation-runner",
            ],
        )
        report_ci = (WORKFLOWS / "images-ci.yml").read_text(encoding="utf-8")
        self.assertIn("-p 'test_image_scan.py'", report_ci)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_release_code_executor_base_is_scanned_in_report_mode(self):
        import yaml

        base = yaml.safe_load(
            (WORKFLOWS / "base-image-publish.yml").read_text(encoding="utf-8")
        )
        inputs = base[True]["workflow_call"]["inputs"]
        self.assertEqual(
            inputs["release-image-scan-enforce"],
            {"required": False, "type": "boolean", "default": False},
        )
        # Opt-in: only the release's code-executor base job turns the scan on.
        self.assertIs(inputs["release-image-scan"]["default"], False)
        dispatch = base[True]["workflow_dispatch"]["inputs"]
        self.assertNotIn("release-image-scan", dispatch)
        steps = base["jobs"]["build"]["steps"]
        names = [step.get("name", "") for step in steps]
        scan = names.index("Image scan (linux/${{ matrix.arch }})")
        self.assertGreater(scan, names.index("Build and push by digest"))
        self.assertLess(scan, names.index("Export digest"))
        scan_step = steps[scan]
        self.assertIn(
            "--statements-lock deploy/release-statements.lock", scan_step["run"]
        )
        self.assertNotIn("deploy/vex/", scan_step["run"])
        self.assertEqual(
            scan_step["env"]["MODE"],
            "${{ inputs.release-image-scan-enforce && 'enforce' || 'report' }}",
        )
        self.assertEqual(
            scan_step["env"]["IMAGE"],
            "docker.io/futureagi/${{ inputs.image }}@${{ steps.build.outputs.digest }}",
        )
        self.assertEqual(
            scan_step["env"]["IMAGE_NAME"], "futureagi/${{ inputs.image }}"
        )
        report_only = "${{ !inputs.release-image-scan-enforce }}"
        for name in (
            "Check release statements pin",
            "Set up release statement tools",
            "Image scan (linux/${{ matrix.arch }})",
        ):
            with self.subTest(step=name):
                step = next(s for s in steps if s.get("name") == name)
                self.assertEqual(step["continue-on-error"], report_only)
                self.assertTrue(step["if"].startswith("inputs.release-image-scan"))
        upload = next(s for s in steps if s.get("name") == "Upload image scan report")
        self.assertEqual(upload["if"], "always() && inputs.release-image-scan")
        self.assertEqual(
            upload["with"]["name"], "image-scan-${{ inputs.image }}-${{ matrix.arch }}"
        )
        self.assertEqual(upload["with"]["retention-days"], 90)

        job = yaml_jobs(WORKFLOWS / "release-images.yml")["code-executor-base"]
        self.assertEqual(job["uses"], "./.github/workflows/base-image-publish.yml")
        self.assertIs(job["with"]["release-image-scan"], True)
        self.assertIs(job["with"]["release-image-scan-enforce"], False)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_release_images_pass_only_declared_reusable_inputs(self):
        # A `with:` key the called workflow does not declare fails only when a
        # tag runs release-images.yml, which pull request CI never does.
        import yaml

        for name, job in yaml_jobs(WORKFLOWS / "release-images.yml").items():
            uses = job.get("uses", "")
            if not uses.startswith("./.github/workflows/"):
                continue
            callee = yaml.safe_load((ROOT / uses).read_text(encoding="utf-8"))
            declared = set(callee[True]["workflow_call"].get("inputs") or {})
            with self.subTest(job=name):
                self.assertLessEqual(set(job.get("with") or {}), declared)

    def test_standalone_ci_builds_every_image_with_the_label_args(self):
        ci = (WORKFLOWS / "standalone-ci.yml").read_text(encoding="utf-8")
        self.assertEqual(ci.count("${{ steps.labels.outputs.args }}"), 5)
        self.assertIn("OCI labels on every image", ci)

    def test_release_pins_the_simulation_runner_base(self):
        release = (WORKFLOWS / "release-images.yml").read_text(encoding="utf-8")
        # The default (feature-complete) backend, by the digest its job
        # published; on a rebuild of the runner alone, the digest the registry
        # serves for that tag.
        self.assertIn(
            "BACKEND_IMAGE=docker.io/futureagi/future-agi:"
            "${{ needs.guard.outputs.version }}@"
            "${{ needs.backend.outputs.digest || needs.resolve-sdk.outputs.backend_digest }}",
            release,
        )
        self.assertIn("tag-suffix: -gpu", release)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_release_publishes_both_backend_variants(self):
        jobs = yaml_jobs(WORKFLOWS / "release-images.yml")
        default, slim = jobs["backend"]["with"], jobs["backend-slim"]["with"]
        for job in (default, slim):
            self.assertEqual(job["image"], "futureagi/future-agi")
            self.assertEqual(job["dockerfile"], "./futureagi/Dockerfile.oss")
            self.assertIn("outputs.move_latest == 'true'", job["push-latest"])
        # The default tags stay the feature-complete variant that the EE and
        # cloud images `uv pip install` on top of.
        self.assertNotIn("IMAGE_VARIANT", default.get("build-args", ""))
        self.assertNotIn("tag-suffix", default)
        for probe in ("uv --version", "git --version", "import daytona, e2b"):
            self.assertIn(probe, default["verify-command"])
        self.assertEqual(slim["tag-suffix"], "-slim")
        self.assertEqual(slim["build-args"].split(), ["IMAGE_VARIANT=slim"])
        self.assertIn("import optuna, gepa", slim["verify-command"])
        # futureagi/standalone is FROM the -slim digest; nothing else is.
        self.assertEqual(
            jobs["standalone-inputs"]["needs"],
            ["guard", "approve", "backend_tests", "build", "backend-slim"],
        )
        pin = jobs["standalone-inputs"]["steps"][-1]["run"]
        self.assertIn('pin BACKEND_IMAGE futureagi/future-agi "${VERSION}-slim"', pin)
        self.assertNotIn("backend-slim", jobs["simulation-runner"]["needs"])
        self.assertIn("backend-slim", jobs["size-report"]["needs"])

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_release_asks_for_one_review(self):
        import yaml

        jobs = yaml_jobs(WORKFLOWS / "release-images.yml")
        reviewed = {
            n for n, job in jobs.items() if job.get("environment") == "production"
        }
        self.assertEqual(reviewed, {"approve"})
        # Every other environment is the one without reviewers, on any event.
        for name, job in jobs.items():
            if name != "approve" and "environment" in job:
                with self.subTest(job=name):
                    self.assertEqual(job["environment"], "production-auto")
        self.assertEqual(jobs["approve"]["needs"], "guard")
        # What the guard checked may have changed while the review waited.
        self.assertEqual(
            jobs["approve"]["steps"][-1]["run"], jobs["guard"]["steps"][0]["run"]
        )
        self.assertEqual(jobs["approve"]["env"], jobs["guard"]["env"])

        def needs(name):
            listed = jobs[name].get("needs", [])
            return [listed] if isinstance(listed, str) else listed

        def gated(name):
            return "approve" in needs(name) or any(gated(n) for n in needs(name))

        # Nothing but the guard runs before the review.
        for name in jobs:
            if name not in ("guard", "approve"):
                with self.subTest(job=name):
                    self.assertTrue(gated(name))
        # `needs` does not hold back a job that runs whatever its needs did: it
        # has to check the review itself, or a job that did.
        approved = "needs.approve.result == 'success'"
        for name, job in jobs.items():
            condition = " ".join(str(job.get("if", "")).split())
            if "always()" not in condition:
                continue
            with self.subTest(job=name):
                if name == "bump-deployment":
                    self.assertIn("needs.release-worker.result == 'success'", condition)
                else:
                    self.assertIn(approved, condition)
        self.assertIn(approved, " ".join(jobs["release-worker"]["if"].split()))
        # The image builds do not ask again.
        for name, job in jobs.items():
            if str(job.get("uses", "")).endswith("build-image-multiarch.yml"):
                with self.subTest(job=name):
                    self.assertEqual(job["with"]["environment"], "production-auto")
        reusable = yaml.safe_load(
            (WORKFLOWS / "build-image-multiarch.yml").read_text(encoding="utf-8")
        )
        for name in ("build", "publish"):
            with self.subTest(job=name):
                self.assertEqual(
                    reusable["jobs"][name]["environment"], "${{ inputs.environment }}"
                )
        # A single-image release-*.yml asks through the default. PyYAML reads
        # the `on` key as True.
        inputs = reusable[True]["workflow_call"]["inputs"]
        self.assertEqual(inputs["environment"]["default"], "production")
        self.assertIs(inputs["enabled"]["default"], True)
        for wrapper in sorted(WORKFLOWS.glob("release-*.yml")):
            if wrapper.name == "release-images.yml":
                continue
            for name, job in yaml_jobs(wrapper).items():
                if str(job.get("uses", "")).endswith("build-image-multiarch.yml"):
                    with self.subTest(workflow=wrapper.name, job=name):
                        self.assertNotIn("environment", job["with"])

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_every_release_component_can_run_alone(self):
        jobs = yaml_jobs(WORKFLOWS / "release-images.yml")
        guard = jobs["guard"]["steps"][0]["run"]
        (names,) = re.findall(r'^all="([a-z -]+)"$', guard, re.MULTILINE)
        components = names.split()

        def selected_by(condition):
            return set(re.findall(r"""'"([a-z-]+)"'""", str(condition)))

        # A matrix image is selected by its matrix name.
        legs = {leg["name"] for leg in jobs["build"]["strategy"]["matrix"]["include"]}
        self.assertEqual(selected_by(jobs["build"]["if"]), legs)
        selection = (
            "contains(needs.guard.outputs.components, format('\"{0}\"', matrix.name))"
        )
        enabled = jobs["build"]["with"]["enabled"]
        self.assertEqual(
            enabled,
            "${{ "
            + selection
            + " && (needs.guard.outputs.channel == 'stable' || github.run_attempt == 1) }}",
        )
        # Evaluate the asserted expression for each standalone selection, not
        # just for an all-components release. Both beta and rc tags are mapped
        # to channel=beta by the guard; only stable images may rebuild on rerun.
        expression = (
            enabled[3:-2]
            .replace(selection, "selected")
            .replace("needs.guard.outputs.channel", "channel")
            .replace("github.run_attempt", "attempt")
        )
        expression = expression.replace("&&", "and").replace("||", "or")
        for leg in legs:
            for component in [*components, ""]:
                for suffix, channel in (
                    ("", "stable"),
                    ("-beta.1", "beta"),
                    ("-rc.1", "beta"),
                ):
                    for attempt in (1, 2, 9):
                        with self.subTest(
                            leg=leg, component=component, suffix=suffix, attempt=attempt
                        ):
                            selected = json.dumps(leg) in json.dumps([component])
                            actual = eval(
                                expression,
                                {"__builtins__": {}},
                                {
                                    "selected": selected,
                                    "channel": channel,
                                    "attempt": attempt,
                                },
                            )
                            self.assertEqual(
                                actual,
                                component == leg and (not suffix or attempt == 1),
                            )
        reusable = yaml_jobs(WORKFLOWS / "build-image-multiarch.yml")
        self.assertEqual(reusable["prepare"]["if"], "inputs.enabled")
        component_of = {
            "serving-gpu": "serving-gpu",
            "code-executor-base-pin": "code-executor",
            "code-executor-base": "code-executor",
            "code-executor": "code-executor",
            "backend": "backend",
            "backend-slim": "backend-slim",
            "standalone-inputs": "standalone",
            "standalone": "standalone",
            "resolve-sdk": "simulation-runner",
            "simulation-runner": "simulation-runner",
            "dispatch-ee": "ee",
            "release-worker": "bump",
            "release-insights-agent": "bump",
            "dispatch-docs": "docs",
            "helm-chart": "helm-chart",
            "build-digests": "update-manifest",
            "update-manifest": "update-manifest",
        }
        for job, component in component_of.items():
            with self.subTest(job=job):
                self.assertEqual(selected_by(jobs[job]["if"]), {component})
        self.assertEqual(legs | set(component_of.values()), set(components))
        # A job that follows builds this run may not have asked for: a skipped
        # one does not stop it, a failed one does.
        for job in (
            "standalone-inputs",
            "standalone",
            "simulation-runner",
            "dispatch-ee",
            "dispatch-docs",
            "helm-chart",
            "build-digests",
            "update-manifest",
        ):
            with self.subTest(job=job):
                condition = " ".join(str(jobs[job]["if"]).split())
                self.assertIn("!cancelled() && !failure()", condition)
                self.assertNotIn("always()", condition)
        # A tag push pins only what it built: a failed build stops the bump.
        worker = " ".join(jobs["release-worker"]["if"].split())
        for built in ("build", "backend", "code-executor"):
            with self.subTest(job="release-worker", built=built):
                self.assertIn(f"needs.{built}.result == 'success'", worker)
        bump = " ".join(jobs["bump-deployment"]["if"].split())
        for built in ("release-worker", "dispatch-ee", "simulation-runner"):
            with self.subTest(job="bump-deployment", built=built):
                self.assertIn(f"needs.{built}.result == 'success'", bump)
        # The Insights agent is optional until vars.INSIGHTS_AGENT_RELEASE_REF
        # is set: the bump takes its outputs but never its result, the job
        # never fails the run by itself, and its outputs come only from the
        # registry-verified step. The per-region pin step decides the rest.
        agent = jobs["release-insights-agent"]
        agent_if = " ".join(agent["if"].split())
        self.assertIn("release-insights-agent", jobs["bump-deployment"]["needs"])
        self.assertNotIn("needs.release-insights-agent.result", bump)
        self.assertIs(agent["continue-on-error"], True)
        self.assertIn("vars.INSIGHTS_AGENT_RELEASE_REF != ''", agent_if)
        for built in ("build", "backend", "code-executor"):
            with self.subTest(job="release-insights-agent", built=built):
                self.assertIn(f"needs.{built}.result == 'success'", agent_if)
        for output in ("digest", "source_sha"):
            with self.subTest(output=output):
                self.assertEqual(
                    agent["outputs"][output],
                    "${{ steps.verified.outputs." + output + " }}",
                )
        self.assertEqual(agent["steps"][-1]["id"], "verified")
        steps = jobs["bump-deployment"]["steps"]
        (pin,) = [s for s in steps if s.get("name") == "Pin the Insights agent per region"]
        (opened,) = [s for s in steps if s.get("name") == "Open bump PR"]
        (verify,) = [
            s
            for s in steps
            if s.get("name") == "Verify no platform image was left behind"
        ]
        # Gate off: the pin step does not run at all, so no values file is
        # touched by Insights logic and every region gets the plain bump.
        self.assertEqual(pin["if"], "vars.INSIGHTS_AGENT_RELEASE_REF != ''")
        self.assertIn("release-insights-agent.py region", pin["run"])
        # Gate on: an enabled region with no verified agent image fails the
        # step (region_action exits 1); nothing holds a region back, and the
        # verify and PR steps cover both regions' values files.
        for step in (pin, verify, opened):
            for held in (
                "hold)",
                "git checkout --",
                "INSIGHTS_HELD",
                "BUMPED_VALUES_FILES",
                "INSIGHTS_DRAIN",
                "gh pr comment",
            ):
                with self.subTest(step=step["name"], held=held):
                    self.assertNotIn(held, step["run"])
        self.assertIn("exit 1", pin["run"])
        for values in (
            "eu/gcp/deployment/values.yaml",
            "us/gcp/deployment/values.yaml",
        ):
            with self.subTest(values=values):
                self.assertIn(values, verify["run"])
        self.assertIn(
            "git add eu/gcp/deployment/values.yaml us/gcp/deployment/values.yaml",
            opened["run"],
        )
        self.assertIn("${INSIGHTS_PINNED_REGIONS:+", opened["run"])
        # Malformed input still stops the job before the PR.
        self.assertNotIn("continue-on-error", pin)
        self.assertNotIn("continue-on-error", jobs["bump-deployment"])
        self.assertLess(steps.index(pin), steps.index(verify))
        self.assertLess(steps.index(verify), steps.index(opened))
        # The runner's base: the backend this run built, else the registry's.
        (digest,) = [
            s for s in jobs["resolve-sdk"]["steps"] if s.get("id") == "backend"
        ]
        self.assertEqual(
            digest["if"],
            "github.event_name == 'workflow_dispatch'"
            " && !contains(needs.guard.outputs.components, '\"backend\"')",
        )

    def _release_guard(
        self, event, ref, version="", components="", *, hub="404", tags="v9.9.9"
    ):
        """Run the guard with `git ls-remote` and Docker Hub stubbed: (exit code,
        selected components, stdout, the Docker Hub URLs it asked for)."""
        script = yaml_jobs(WORKFLOWS / "release-images.yml")["guard"]["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            stubs = Path(tmp) / "bin"
            stubs.mkdir()
            listing = "".join(f"0000\trefs/tags/{tag}\n" for tag in tags.split())
            (stubs / "git").write_text(f"#!/bin/sh\nprintf '%s' '{listing}'\n")
            (stubs / "curl").write_text(
                "#!/bin/sh\n"
                'for last in "$@"; do :; done\n'
                f'echo "$last" >> "{tmp}/urls"\n'
                f"printf '%s' '{hub}'\n" + ("exit 7\n" if hub == "000" else "")
            )
            for stub in stubs.iterdir():
                stub.chmod(0o755)
            output = Path(tmp) / "output"
            output.touch()
            proc = subprocess.run(
                ["bash", "-c", script],
                env={
                    "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
                    "GITHUB_OUTPUT": str(output),
                    "GITHUB_EVENT_NAME": event,
                    "GITHUB_REF": ref,
                    "GITHUB_REF_NAME": ref.rsplit("/", 1)[-1],
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "future-agi/future-agi",
                    "REQUESTED_VERSION": version,
                    "REQUESTED_COMPONENTS": components,
                },
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            values = dict(
                line.split("=", 1) for line in output.read_text().splitlines()
            )
            urls_file = Path(tmp) / "urls"
            urls = urls_file.read_text().split() if urls_file.exists() else []
        selected = json.loads(values["components"]) if proc.returncode == 0 else None
        return proc.returncode, selected, proc.stdout, urls

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    @unittest.skipUnless(shutil.which("jq"), "jq unavailable")
    def test_release_guard_selects_components(self):
        guard = self._release_guard
        code, selected, _, urls = guard("push", "refs/tags/v9.9.9")
        self.assertEqual(code, 0)
        self.assertEqual(selected[0], "frontend")
        self.assertEqual(selected[-1], "bump")
        self.assertEqual(len(selected), 15)
        self.assertIn("update-manifest", selected)
        self.assertEqual(urls, [])
        # A dispatch without a list is the deployment bump retry, from any ref
        # and for any version.
        for components in ("", "bump"):
            with self.subTest(components=components):
                self.assertEqual(
                    guard(
                        "workflow_dispatch",
                        "refs/heads/main",
                        "v9.9.8",
                        components,
                        tags="v9.9.8 v9.9.9",
                    )[:2],
                    (0, ["bump"]),
                )
        self.assertEqual(
            guard("workflow_dispatch", "refs/heads/main", "v9.9.9", "ee, docs")[:2],
            (0, ["ee", "docs"]),
        )
        refused = {
            "frontned": "unknown component",
            "frontend;id": "comma-separated list",
            "frontend\nx=1": "comma-separated list",
            # The bump would not wait for what the same run builds.
            "ee,bump": "'bump' on its own",
            "serving, bump": "'bump' on its own",
            # An image is built from the tag it belongs to.
            "frontend": "from the tag v9.9.9",
            "serving-gpu": "from the tag v9.9.9",
            "backend": "from the tag v9.9.9",
            "standalone": "from the tag v9.9.9",
            "simulation-runner": "from the tag v9.9.9",
            "helm-chart": "from the tag v9.9.9",
        }
        for components, message in refused.items():
            with self.subTest(components=components):
                code, _, out, urls = guard(
                    "workflow_dispatch", "refs/heads/main", "v9.9.9", components
                )
                self.assertEqual(code, 1)
                self.assertIn(message, out)
                self.assertEqual(urls, [])

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    @unittest.skipUnless(shutil.which("jq"), "jq unavailable")
    def test_release_guard_builds_only_what_is_new(self):
        guard = self._release_guard
        tag = "refs/tags/v9.9.9"
        hub = "https://hub.docker.com/v2/repositories/futureagi"
        published = {
            "frontend": f"{hub}/frontend/tags/v9.9.9",
            "agentcc-gateway": f"{hub}/agentcc-gateway/tags/v9.9.9",
            "serving": f"{hub}/serving/tags/v9.9.9",
            "fi-collector": f"{hub}/fi-collector/tags/v9.9.9",
            "serving-gpu": f"{hub}/serving/tags/v9.9.9-gpu",
            "code-executor": f"{hub}/code-executor/tags/v9.9.9",
            "backend": f"{hub}/future-agi/tags/v9.9.9",
            "backend-slim": f"{hub}/future-agi/tags/v9.9.9-slim",
            "standalone": f"{hub}/standalone/tags/v9.9.9",
        }
        for component, url in published.items():
            with self.subTest(component=component):
                self.assertEqual(
                    guard("workflow_dispatch", tag, "v9.9.9", component),
                    (0, [component], f'components: ["{component}"]\n', [url]),
                )
                # Published already, or Docker Hub did not say: no build.
                for answer, message in {
                    "200": "already exists",
                    "429": "could not check",
                    "000": "could not check",
                }.items():
                    code, _, out, _ = guard(
                        "workflow_dispatch", tag, "v9.9.9", component, hub=answer
                    )
                    self.assertEqual(code, 1, answer)
                    self.assertIn(message, out)
        # resolve-sdk and helm-release.yml refuse a published runner and chart.
        for component in ("simulation-runner", "helm-chart"):
            with self.subTest(component=component):
                self.assertEqual(
                    guard("workflow_dispatch", tag, "v9.9.9", component)[::3],
                    (0, []),
                )
        # A build moves the minor alias, so only the newest release is built;
        # 9.10 is newer than 9.9.
        for component in ("serving", "ee", "helm-chart"):
            with self.subTest(component=component):
                code, _, out, urls = guard(
                    "workflow_dispatch",
                    tag,
                    "v9.9.9",
                    component,
                    tags="v9.9.9 v9.10.0 v9.10.1-rc1",
                )
                self.assertEqual(code, 1)
                self.assertIn("newest release (v9.10.0)", out)
                self.assertEqual(urls, [])
        code, _, out, _ = guard("workflow_dispatch", tag, "v9.9.9", "serving", tags="")
        self.assertEqual(code, 1)
        self.assertIn("could not read the release tags", out)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_standalone_ci_builds_the_slim_backend(self):
        ci = (WORKFLOWS / "standalone-ci.yml").read_text(encoding="utf-8")
        steps = yaml_jobs(WORKFLOWS / "standalone-ci.yml")["standalone-install"][
            "steps"
        ]
        backend = next(
            s
            for s in steps
            if s.get("with", {}).get("file") == "futureagi/Dockerfile.oss"
        )
        self.assertIn("IMAGE_VARIANT=slim", backend["with"]["build-args"].split())
        self.assertIn("check futureagi/future-agi -slim", ci)


class Docs(unittest.TestCase):
    """deploy/images.toml, from which the images page of the docs site is
    rendered, covers every released image and every label."""

    def setUp(self):
        with (ROOT / "deploy" / "images.toml").open("rb") as handle:
            self.data = tomllib.load(handle)

    def test_every_released_image_is_documented(self):
        release = (WORKFLOWS / "release-images.yml").read_text(encoding="utf-8")
        images = set(re.findall(r"\bimage:\s*(futureagi/[a-z0-9-]+)", release))
        self.assertIn("futureagi/future-agi-simulation-runner", images)
        described = {image["name"] for image in self.data["image"]}
        for image in images | {"futureagi/code-executor-base"}:
            with self.subTest(image=image):
                self.assertIn(image, described)

    def test_every_label_is_documented(self):
        documented = [label["name"] for label in self.data["label"]]
        self.assertEqual(len(documented), len(set(documented)))
        prefix = "org.opencontainers.image."
        expected = set(FIXED_LABELS) | {
            prefix + name for name in ("title", "description", "licenses")
        }
        self.assertEqual(set(documented), expected)
        values = {label["name"]: label["value"] for label in self.data["label"]}
        # A fixed literal label is stated as the Dockerfiles set it.
        for name, value in FIXED_LABELS.items():
            if "${" not in value and name != prefix + "documentation":
                with self.subTest(label=name):
                    self.assertIn(f"`{value}`", values[name])
        for license_ in (APACHE, WITH_EE):
            self.assertIn(f"`{license_}`", values[prefix + "licenses"])


if __name__ == "__main__":
    unittest.main()
