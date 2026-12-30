"""./bin/install --with-omega, run whole in a clean checkout with a stand-in Docker.

The stand-in answers what the installer asks Docker before it starts anything:
which images are here, which volumes and containers a project has. The tests
look at what a customer is left with: the exit code, what the installer says
is missing, and .env byte for byte. Runs that pass the check end at --no-up;
Omega's readiness wait is run on its own, with the containers' states given.
Nothing here starts Docker."""

from __future__ import annotations

import base64
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

EE_IMAGE = "futureagi/omega-ee:local"
CONSOLE_IMAGE = "futureagi/omega-console-static:local"
STANDALONE_OVERLAY = "deploy/docker-compose.omega.standalone.yml"
DISTRIBUTED_OVERLAY = "deploy/docker-compose.omega.distributed.yml"
KEY_SETTINGS = (
    "OMEGA_HOST_EVENTS_SECRETS_FILE",
    "OMEGA_ASSERTION_JWKS_FILE",
    "OMEGA_ISSUER_PRIVATE_KEY_PATH",
    "OMEGA_GATEWAY_ROUTE_POLICY_FILE",
)

# What the installer reads from the checkout.
CHECKOUT = (
    ".env.example",
    "bin",
    "deploy",
    "docker-compose.yml",
    "docker-compose.distributed.yml",
    "services/omega-gateway",
)

FAKE_DOCKER = """\
import json, os, re, signal, sys

args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_CALLS"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
images = os.environ["FAKE_IMAGES"].split()
if os.environ.get("FAKE_STOP") and os.environ["FAKE_STOP"] in " ".join(args):
    # Ctrl-C reaches every process of the terminal.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    os.killpg(os.getpgrp(), signal.SIGINT)
if "build" in args[:2]:
    with open(".env", "a", encoding="utf-8") as env:
        env.write(os.environ.get("FAKE_EDIT", ""))
    sys.exit(0 if os.environ.get("FAKE_BUILDS") else 1)
if args[:1] == ["info"]:
    print("{}" if "--format" in args and "json" in " ".join(args) else "17179869184")
elif args[:2] == ["compose", "version"]:
    print("2.40.0")
elif args[:2] == ["image", "inspect"]:
    sys.exit(0 if args[-1] in images else 1)
elif args[:1] == ["run"]:
    # `run ... IMAGE -c 'test -f <file of the sign-in>'`
    sys.exit(1 if args[-3] in os.environ.get("FAKE_OLD_RELEASES", "").split() else 0)
elif args[:1] == ["pull"]:
    if args[-1] not in os.environ.get("FAKE_REGISTRY", "").split():
        # Docker names the image without its tag here.
        name = args[-1].rsplit(":", 1)[0]
        sys.stderr.write(f"pull access denied for {name}, may require login\\n")
        sys.exit(1)
elif args[:2] == ["volume", "inspect"]:
    sys.exit(0 if args[-1] in os.environ.get("FAKE_VOLUMES", "").split() else 1)
elif args[:2] == ["compose", "config"]:
    # What Compose reads: the shell before .env, and no stack when a file or a
    # setting the overlay asks for is missing.
    entry = re.compile(r"(?:export )?(\\w+)(?:=|: )(.*)")
    said = dict(m.groups() for m in map(entry.match, open(".env")) if m)
    def setting(name, default=""):
        value = said.get(name, "").strip()
        value = value if value[:1] == '"' else value.split(" #")[0].strip()
        # It fills in variables of .env, not those of a value from the shell.
        if value[:1] == '"':
            value = value[1:-1].replace("\\\\\\\\", "\\\\")
        value = value[1:-1] if value[:1] == "'" else os.path.expandvars(value)
        return os.environ.get(name, value) or default
    def refuse(text):
        sys.stderr.write('time="x" level=warning msg="a warning"\\n' + text + "\\n")
        sys.exit(15)
    files = setting("COMPOSE_FILE", "docker-compose.yml")
    files = files.split(setting("COMPOSE_PATH_SEPARATOR", ":"))
    omega = any("docker-compose.omega." in file for file in files)
    needed = ("OMEGA_HOST_EVENTS_SECRETS_FILE", "OMEGA_ASSERTION_JWKS_FILE")
    for file in files:
        if not os.path.isfile(file):
            refuse(f"open {os.path.abspath(file)}: no such file or directory")
        # The files of the checkout are not read closely here.
        ours = file.startswith("deploy/") or "override" not in file and "compose." in file
        text = "" if ours else open(file).read()
        for name in re.findall(r"\\$\\{(\\w+):\\?", text):
            if not setting(name):
                refuse(f"required variable {name} is missing a value: is missing")
        if name := re.search(r"port \\$\\{(\\w+)\\}", text):
            refuse(f"invalid hostPort: {setting(name[1])}")
        # Compose names only a piece of a value with colons in it.
        if name := re.search(r"address \\$\\{(\\w+)\\}", text):
            refuse(f"invalid IP address: {setting(name[1]).split(':')[1]}")
        if name := re.search(r"env_file: (\\S+)", text):
            if not os.path.exists(name[1]):
                refuse(f"env file {os.path.abspath(name[1])} not found: stat")
    if omega and not all(map(setting, needed)):
        refuse("required variable of the overlay is missing a value")
    services = {"app": {"image": "futureagi/standalone:local"}}
    # Compose reads `*` as every profile.
    if omega and {"omega", "*"} & set(setting("COMPOSE_PROFILES").split(",")):
        services["omega-gateway"] = {"image": "futureagi/omega-gateway:local"}
    if any("!reset" in open(file).read() for file in files if "override" in file):
        services.pop("omega-gateway", None)
    project = setting("COMPOSE_PROJECT_NAME", "futureagi")
    if os.environ.get("FAKE_ODD_CONFIG"):
        print("name:", project)
    elif args[2:] == []:
        print("services:")
        for name, service in services.items():
            print(f"  {name}:\\n    image: {service['image']}")
    elif args[2:] == ["--format", "json"]:
        print(json.dumps({"name": project, "services": services}, indent=2))
elif args[:1] == ["ps"] or args[:2] == ["volume", "ls"] or "down" in args:
    pass
else:
    # A project with no containers.
    sys.exit(1)
"""


def parse_env(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class WithOmegaTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="omega-install-")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.checkout = base / "future-agi"
        self.checkout.mkdir()
        for name in CHECKOUT:
            source, target = ROOT / name, self.checkout / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(
                    source,
                    target,
                    ignore=shutil.ignore_patterns(
                        "tests", "test", "node_modules", "helm"
                    ),
                )
            else:
                shutil.copy2(source, target)
        self.env_file = self.checkout / ".env"
        self.shims = base / "shims"
        self.shims.mkdir()
        docker = self.shims / "docker"
        docker.write_text(f"#!{sys.executable} -I\n{FAKE_DOCKER}", encoding="utf-8")
        docker.chmod(0o700)
        self.calls_file = base / "calls.jsonl"

    def install(self, *args: str, **docker):
        return self.run_script("./bin/install", "--with-omega", "-y", *args, **docker)

    def run_script(
        self,
        *command: str,
        images: tuple[str, ...] = (),
        registry: str = "",
        old: str = "",
        volumes: str = "",
        shell: dict[str, str] | None = None,
    ):
        self.calls_file.write_text("")
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OMEGA_", "COMPOSE_", "FAGI_", "FI_"))
        }
        env.update(
            PATH=f"{self.shims}{os.pathsep}{os.environ['PATH']}",
            CI="1",
            FAKE_IMAGES=" ".join(images),
            FAKE_REGISTRY=registry,
            FAKE_OLD_RELEASES=old,
            FAKE_VOLUMES=volumes,
            FAKE_DOCKER_CALLS=str(self.calls_file),
            **(shell or {}),
        )
        result = subprocess.run(
            ["/bin/bash", *command],
            cwd=self.checkout,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
            start_new_session=True,
        )
        self.output = result.stdout + result.stderr
        return result

    def docker_calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def last_line_with(self, text: str) -> str:
        return [line for line in self.output.splitlines() if text in line][-1]

    def settings(self) -> dict[str, str]:
        return parse_env(self.env_file.read_text())

    # ---- a run that cannot add Omega ----

    def test_a_clean_checkout_without_the_images_is_left_clean(self) -> None:
        for flags in ((), ("--no-up",), ("--distributed",), ("--from-source",)):
            with self.subTest(flags=flags):
                result = self.install(*flags)
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertFalse(self.env_file.exists())
                self.assertFalse((self.checkout / ".futureagi-omega").exists())
                # Both at once, each with the command that makes it.
                for image in (EE_IMAGE, CONSOLE_IMAGE):
                    self.assertIn(f"-t {image} .", self.output)
                self.assertIn("deploy/README.md", self.output)
                self.assertNotIn("Re-run with --from-source", self.output)
                self.assertNotIn("unbound variable", self.output)
                # The command to repeat, with the options of this run.
                retry = " ".join(self.last_line_with("then re-run ").split())
                for flag in ("./bin/install", *flags, "--with-omega", "-y"):
                    self.assertIn(flag, retry)
                self.assertFalse(
                    [c for c in self.docker_calls() if "up" in c or "build" in c]
                )

    def test_an_install_that_runs_keeps_its_settings_file(self) -> None:
        self.env_file.write_text("COMPOSE_PROJECT_NAME=mine\nFRONTEND_PORT=3100\n")
        before = self.env_file.read_bytes()
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.env_file.read_bytes(), before)

    def test_every_missing_thing_is_listed_at_once(self) -> None:
        folder = self.checkout / "made-by-docker.json"
        folder.mkdir()
        self.env_file.write_text(
            f"OMEGA_HOST_EVENTS_SECRETS_FILE={folder}\n"
            "OMEGA_GATEWAY_ROUTE_POLICY_FILE=/does/not/exist.json\n"
            "OMEGA_ASSERTION_ISSUER=http://localhost/omega\n"
            "OMEGA_CONSOLE_STATIC_DIR=/does/not/exist\n"
            "OMEGA_EE_IMAGE=registry.example/omega-ee:1.2.3\n"
        )
        before = self.env_file.read_bytes()
        self.assertNotEqual(self.install().returncode, 0)
        for name in (
            "OMEGA_HOST_EVENTS_SECRETS_FILE names a folder",
            "OMEGA_GATEWAY_ROUTE_POLICY_FILE names a file that is missing",
            "OMEGA_ASSERTION_ISSUER has to start with https://",
            "OMEGA_CONSOLE_STATIC_DIR",
            "cannot pull the image in OMEGA_EE_IMAGE",
        ):
            self.assertIn(name, self.output)
        self.assertEqual(self.env_file.read_bytes(), before)

    def test_addresses_the_gateway_would_refuse_are_named(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        lan = "http://192.0.2.10:3000"
        for lines, said in (
            ("OMEGA_ALLOWED_ORIGINS=futureagi.example.com", "has to be an address"),
            (f"OMEGA_ALLOWED_ORIGINS={lan}", "add 192.0.2.10 to OMEGA_GATEWAY_LOCAL"),
            ("OMEGA_REMOTE_BASE_URL=http://192.0.2.10:8787", "add 192.0.2.10 to"),
            ("OMEGA_ALLOWED_ORIGINS=http://localhost:3100,https://ai.example.com", ""),
            ("OMEGA_REMOTE_BASE_URL=https://omega.example.com:8443", ""),
            ("OMEGA_ALLOWED_ORIGINS=http://[::1]:3000", ""),
            ("OMEGA_ALLOWED_ORIGINS=https://ai.example.com/", ""),
            ("OMEGA_ALLOWED_ORIGINS=https://ai.example.com/app", "without a path"),
            ("OMEGA_REMOTE_BASE_URL=https://omega.example.com/base", ""),
            ("OMEGA_REMOTE_BASE_URL=https://me@omega.example.com", "a user name"),
            ("OMEGA_REMOTE_BASE_URL=https://omega.example.com/?a=1", "a user name"),
            ("OMEGA_ASSERTION_ISSUER=https://ai.example.com/omega", ""),
            ("OMEGA_ASSERTION_ISSUER=https://me@ai.example.com", "ISSUER has to be"),
            ("OMEGA_ASSERTION_ISSUER=https://ai.example.com?a=1", "ISSUER has to be"),
            ("OMEGA_ASSERTION_ISSUER=https://ai.example.com/o m", "ISSUER has to be"),
            ("OMEGA_ALLOWED_ORIGINS=https://a.example https://b.example", "a comma"),
            ("OMEGA_ALLOWED_ORIGINS=https://a.example , https://b.example", ""),
            ("OMEGA_ALLOWED_ORIGINS=https:///", "has to be an address"),
            ("OMEGA_ALLOWED_ORIGINS=https://me@", "has to be an address"),
            ("OMEGA_ALLOWED_ORIGINS=https://a%20b.example", "has to be an address"),
            ("OMEGA_ALLOWED_ORIGINS=https://a<b.example", "has to be an address"),
            ("OMEGA_ALLOWED_ORIGINS=https://192.0.2.256:3000", "has to be an address"),
            ("OMEGA_ALLOWED_ORIGINS=https://192.0.2.255:3000", ""),
            ("OMEGA_ALLOWED_ORIGINS=https://ai.example.com:web", "is not a number"),
            ("OMEGA_ALLOWED_ORIGINS=https://ai.example.com:000443", ""),
            ("OMEGA_REMOTE_BASE_URL=https://omega.example.com/@team/base", ""),
            ("OMEGA_REMOTE_BASE_URL=https://omega.example.com/base?", ""),
            # Over two lines, as a quoted value may be.
            (f'OMEGA_ALLOWED_ORIGINS="https://a.example,\n{lan}"', "plain http"),
            ('OMEGA_ALLOWED_ORIGINS="https://a.example,\nhttps://b.example"', ""),
            ('OMEGA_ALLOWED_ORIGINS="https://a.example\nhttps://b.example"', "a comma"),
            ('OMEGA_GATEWAY_LOCAL_HOSTS="box\nmy_box"', "HOSTS has to be names"),
            (f"OMEGA_ALLOWED_ORIGINS={lan}\nOMEGA_GATEWAY_LOCAL_HOSTS=a\xa0192.0.2.10", ""),
            ("OMEGA_ALLOWED_ORIGINS=https://ai.example.com:99999", "above 65535"),
            ("OMEGA_GATEWAY_LOCAL_HOSTS=http://box", "HOSTS has to be names"),
            ("OMEGA_GATEWAY_LOCAL_HOSTS=box:3000", "HOSTS has to be names"),
            ("OMEGA_GATEWAY_LOCAL_HOSTS=my_box", "HOSTS has to be names"),
            (
                f"OMEGA_ALLOWED_ORIGINS={lan}\nOMEGA_GATEWAY_LOCAL_HOSTS=a, 192.0.2.10",
                "",
            ),
            # Listed as the gateway reads it.
            (f"OMEGA_ALLOWED_ORIGINS={lan}\nOMEGA_GATEWAY_LOCAL_HOSTS=a 192.0.2.10", ""),
            (
                "OMEGA_ALLOWED_ORIGINS=http://Box:3000\nOMEGA_GATEWAY_LOCAL_HOSTS=BOX",
                "",
            ),
        ):
            with self.subTest(lines=lines):
                self.env_file.write_text(f"{lines}\n")
                result = self.install("--no-up", images=images)
                self.assertEqual(result.returncode != 0, bool(said), self.output)
                self.assertIn(said, self.output)

    def test_a_star_is_named_once(self) -> None:
        self.env_file.write_text("OMEGA_ALLOWED_ORIGINS=*\n")
        result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.output.count("OMEGA_ALLOWED_ORIGINS has to be"), 1)

    def test_a_stack_chosen_in_the_shell_without_omega_is_refused(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        for name, value, enough in (
            (
                "COMPOSE_FILE",
                "docker-compose.yml",
                f"docker-compose.yml:{STANDALONE_OVERLAY}",
            ),
            (
                "COMPOSE_PROFILES",
                "extra",
                "extra,omega,omega-console-bundle,omega-ee",
            ),
            # The Omega server and the Console files would be missing.
            ("COMPOSE_PROFILES", "omega", "*"),
        ):
            with self.subTest(setting=name):
                result = self.install("--no-up", images=images, shell={name: value})
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn(f"Run: unset {name}", self.output)
                self.assertFalse(self.env_file.exists())
                result = self.install("--no-up", images=images, shell={name: enough})
                self.assertEqual(result.returncode, 0, self.output)
                self.env_file.unlink()

    def test_a_stack_compose_cannot_read_is_taken_back(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        override = self.checkout / "docker-compose.override.yml"
        override.write_text("services: {omega-gateway: !reset null}\n")
        folder = self.checkout / ".futureagi-omega"
        distributed = "docker-compose.distributed.yml"
        gone = "open {}/gone.yml: no such file or directory".format(self.checkout)
        for listed, flags, volumes, said in (
            ("", (), "", "has no omega-gateway service"),
            ("COMPOSE_FILE=docker-compose.yml:gone.yml\n", (), "", gone),
            # Every later command would fail too.
            ("COMPOSE_FILE=docker-compose.yml:gone.yml\n", ("--force",), "", gone),
            # An install that runs: its stack is written down early.
            (
                f"COMPOSE_FILE={distributed}:gone.yml\n",
                ("--distributed",),
                "futureagi_minio-data",
                gone,
            ),
        ):
            with self.subTest(listed=listed, flags=flags):
                text = f"# mine\n{listed}FRONTEND_PORT=3100\n\n\n"
                self.env_file.write_text(text)
                result = self.install("--no-up", *flags, images=images, volumes=volumes)
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn(said, self.output)
                self.assertNotIn("a warning", self.output)
                self.assertEqual(self.env_file.read_text(), text)
                self.assertFalse(folder.exists())
        # Without a .env before, none is left; keys from before stay.
        self.env_file.unlink()
        self.assertEqual(
            self.run_script("services/omega-gateway/scripts/init-keys.sh").returncode, 0
        )
        keys = {file.name: file.read_bytes() for file in folder.iterdir()}
        self.assertNotEqual(self.install("--no-up", images=images).returncode, 0)
        self.assertFalse(self.env_file.exists())
        self.assertEqual(
            {file.name: file.read_bytes() for file in folder.iterdir()}, keys
        )
        # A link is a link again.
        shared = self.checkout / "shared.env"
        shared.write_text("FRONTEND_PORT=3100\n")
        self.env_file.symlink_to("shared.env")
        self.assertNotEqual(self.install("--no-up", images=images).returncode, 0)
        self.assertEqual(os.readlink(self.env_file), "shared.env")
        self.assertEqual(shared.read_text(), "FRONTEND_PORT=3100\n")
        self.env_file.unlink()
        # A setting of the shell is not in .env, so its message names it.
        self.assertNotIn("set in your shell", self.output)
        for entry, said, flags, stops in (
            ("gone", "cannot read", (), True),
            ("gone", "cannot read", ("--force",), True),
            ("docker-compose.override", "no omega-gateway", (), True),
            # Future AGI runs without Omega.
            ("docker-compose.override", "no omega-gateway", ("--force",), False),
        ):
            with self.subTest(shell=entry, flags=flags):
                self.env_file.write_text("")
                listed = f"docker-compose.yml:{STANDALONE_OVERLAY}:{entry}.yml"
                result = self.install(
                    "--no-up", *flags, images=images, shell={"COMPOSE_FILE": listed}
                )
                self.assertEqual(result.returncode != 0, stops, self.output)
                self.assertIn(said, self.output)
                self.assertIn("COMPOSE_FILE is set in your shell", self.output)
                self.assertEqual(bool(self.settings().get("COMPOSE_FILE")), not stops)

    def test_a_file_of_your_own_may_ask_for_what_the_installer_makes(self) -> None:
        override = self.checkout / "docker-compose.override.yml"
        for name in ("OMEGA_OS_API_KEY", "OMEGA_REMOTE_BASE_URL", "REDIS_PASSWORD"):
            with self.subTest(name=name):
                override.write_text(f"# KEY: ${{{name}:?is missing}}\n")
                self.env_file.write_text("")
                result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
                self.assertEqual(result.returncode, 0, self.output)
                self.assertTrue(self.settings()[name])
        # With --no-up the customer may still fill in what only they know.
        for text, said in (
            ("# KEY: ${MINE:?is missing}\n", "required variable MINE is missing a value"),
            ("env_file: mine.env\n", "env file {}/mine.env not found".format(self.checkout)),
        ):
            with self.subTest(text=text):
                override.write_text(text)
                self.env_file.write_text("")
                result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
                self.assertEqual(result.returncode, 0, self.output)
                self.assertIn(f"Before you start the stack: {said}", self.output)
                self.assertTrue(self.settings()["COMPOSE_FILE"])
                # A start would fail, so there it stops.
                before = "CODE_EXECUTOR_APPARMOR_PROFILE=unconfined\n"
                self.env_file.write_text(before)
                result = self.install(
                    "--skip-sandbox-profile", images=(EE_IMAGE, CONSOLE_IMAGE)
                )
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn(f"It says: {said}", self.output)
                self.assertEqual(self.env_file.read_text(), before)

    def test_a_file_of_your_own_may_ask_for_the_tags_of_a_source_build(self) -> None:
        override = self.checkout / "docker-compose.override.yml"
        images = (EE_IMAGE, CONSOLE_IMAGE)
        for stack, names in (
            ((), ("FUTURE_AGI_VERSION", "CODE_EXECUTOR_VERSION")),
            (("--distributed",), ("FRONTEND_VERSION", "FI_COLLECTOR_VERSION")),
        ):
            for name in names:
                for flags in (("--no-up",), ("--skip-sandbox-profile",)):
                    with self.subTest(name=name, flags=flags):
                        override.write_text(f"# image: a:${{{name}:?which version}}\n")
                        self.env_file.write_text(
                            "CODE_EXECUTOR_APPARMOR_PROFILE=unconfined\n"
                        )
                        result = self.install(
                            "--from-source", *stack, *flags, images=images
                        )
                        self.assertNotIn("cannot read the stack", self.output)
                        self.assertNotIn("Before you start the stack", self.output)
                        if flags == ("--no-up",):
                            self.assertEqual(result.returncode, 0, self.output)
                            self.assertIn(
                                "docker-compose.omega.", self.settings()["COMPOSE_FILE"]
                            )
                        else:
                            # The stand-in builds nothing, so the build is the next stop.
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("Building futureagi/", self.output)

    def test_a_run_that_is_stopped_while_compose_reads_goes_back(self) -> None:
        text = "# mine\nFRONTEND_PORT=3100\n"
        self.env_file.write_text(text)
        result = self.install(
            "--no-up", images=(EE_IMAGE, CONSOLE_IMAGE), shell={"FAKE_STOP": "config --quiet"}
        )
        self.assertEqual(result.returncode, -signal.SIGINT, self.output)
        self.assertEqual(self.env_file.read_text(), text)
        self.assertFalse((self.checkout / ".futureagi-omega").exists())

    def reads_the_stack(self) -> bool:
        """Whether a later `docker compose` command of the customer works."""
        return self.run_script("-c", "docker compose config").returncode == 0

    def test_a_run_that_ends_before_the_start_goes_back(self) -> None:
        # Compose reads this file only with a version, which a source build writes last.
        (self.checkout / "docker-compose.override.yml").write_text(
            "# image: a:${FUTURE_AGI_VERSION:?which version}\n"
        )
        executor = self.checkout / "futureagi/code-executor/Dockerfile"
        executor.parent.mkdir(parents=True)
        executor.write_text("ARG CODE_EXECUTOR_BASE=a:1\n")
        app = "futureagi/standalone:local"
        text = "# mine\nCODE_EXECUTOR_APPARMOR_PROFILE=unconfined\n\n"
        version = "FUTURE_AGI_VERSION=local\n"
        source, distributed = "--from-source", "--distributed"
        stop, builds = {"FAKE_STOP": "build"}, {"FAKE_BUILDS": "1"}
        for flags, before, images, shell, code, said in (
            ((source,), text, (), {}, 1, "Building futureagi/future-agi:local failed"),
            ((source, distributed), text, (), {}, 1, "future-agi:local failed"),
            ((source,), text, (), stop, -signal.SIGINT, "Building images"),
            # The build is good, but a published image cannot be had.
            ((source,), text, (), builds, 1, "is not built yet"),
            ((), text + version, (), {}, 1, "is not built yet"),
            ((), text + version, (app,), {}, 1, "build omega-gateway failed"),
            ((), text + version, (app,), stop, -signal.SIGINT, "Starting the stack"),
            ((distributed,), text + version, (app,), {}, 1, "compose build failed"),
        ):
            with self.subTest(flags=flags, images=images, shell=shell):
                self.env_file.write_text(before)
                result = self.install(
                    "--skip-sandbox-profile",
                    *flags,
                    images=(EE_IMAGE, CONSOLE_IMAGE, *images),
                    shell=shell,
                )
                self.assertEqual(result.returncode, code, self.output)
                self.assertIn(said, self.output)
                self.assertIn("Nothing was started, and .env is as it was", self.output)
                self.assertNotIn("lists Omega", self.output)
                self.assertFalse([c for c in self.docker_calls() if "up" in c])
                self.assertEqual(self.env_file.read_text(), before)
                self.assertFalse((self.checkout / ".futureagi-omega").exists())
        self.assertTrue(self.reads_the_stack(), self.output)

    def test_ctrl_c_at_the_account_question_goes_back(self) -> None:
        text = "CODE_EXECUTOR_APPARMOR_PROFILE=unconfined\n"
        self.env_file.write_text(text)
        for typed in (b"\x03", b"me@example.com\rMe\rsecret\x03"):
            with self.subTest(typed=typed):
                output, status, echo = self.type_at("Email", typed)
                self.assertEqual(status, -signal.SIGINT, output)
                self.assertIn("Nothing was started, and .env is as it was", output)
                self.assertEqual(self.env_file.read_text(), text)
                self.assertFalse((self.checkout / ".futureagi-omega").exists())
                self.assertTrue(echo, "the terminal no longer shows what is typed")

    def type_at(self, question: str, typed: bytes) -> tuple[str, int, bool]:
        """Runs the installer on a terminal. Returns what it showed, how it ended
        and whether the terminal still shows what is typed."""
        env = {
            key: value
            for key, value in os.environ.items()
            if key != "CI" and not key.startswith(("OMEGA_", "COMPOSE_", "FAGI_", "FI_"))
        }
        env.update(
            PATH=f"{self.shims}{os.pathsep}{os.environ['PATH']}",
            FAKE_IMAGES=f"{EE_IMAGE} {CONSOLE_IMAGE}",
            FAKE_DOCKER_CALLS=str(self.calls_file),
        )
        command = ["./bin/install", "--with-omega", "--skip-sandbox-profile"]
        pid, terminal = pty.fork()
        if pid == 0:
            os.chdir(self.checkout)
            os.execve("/bin/bash", ["/bin/bash", *command], env)
        self.addCleanup(os.close, terminal)
        shown, keys, deadline = b"", [bytes([key]) for key in typed], time.time() + 120
        asked = False
        while time.time() < deadline:
            ready, _, _ = select.select([terminal], [], [], 0.2)
            if ready:
                try:
                    shown += os.read(terminal, 65536)
                except OSError:  # Linux says so when the other side is closed.
                    break
                asked = asked or question.encode() in shown
            elif asked and keys:
                # One at a time, as somebody types: each question takes its own.
                os.write(terminal, keys.pop(0))
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
        else:
            os.kill(pid, signal.SIGKILL)
        if not done:
            _, status = os.waitpid(pid, 0)
        echo = bool(termios.tcgetattr(terminal)[3] & termios.ECHO)
        return shown.decode(errors="replace"), os.waitstatus_to_exitcode(status), echo

    def test_what_somebody_else_wrote_during_the_build_stays(self) -> None:
        executor = self.checkout / "futureagi/code-executor/Dockerfile"
        executor.parent.mkdir(parents=True)
        executor.write_text("ARG CODE_EXECUTOR_BASE=a:1\n")
        self.env_file.write_text("CODE_EXECUTOR_APPARMOR_PROFILE=unconfined\n")
        # The second one ends after the installer wrote its tags to .env.
        for shell in ({}, {"FAKE_BUILDS": "1"}):
            with self.subTest(shell=shell):
                result = self.install(
                    "--from-source",
                    "--skip-sandbox-profile",
                    images=(EE_IMAGE, CONSOLE_IMAGE),
                    shell={"FAKE_EDIT": "MINE=1\n", **shell},
                )
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn("stays as it is now and lists Omega", self.output)
                self.assertEqual(self.settings()["MINE"], "1")
                self.assertIn("docker-compose.omega.", self.settings()["COMPOSE_FILE"])
                for name in KEY_SETTINGS:
                    self.assertTrue(Path(self.settings()[name]).is_file(), name)

    def test_once_the_stack_starts_the_settings_stay(self) -> None:
        # Its volumes are made with the passwords in .env.
        for flags in ((), ("--distributed",)):
            with self.subTest(flags=flags):
                self.env_file.write_text(
                    "CODE_EXECUTOR_APPARMOR_PROFILE=unconfined\n"
                    "FUTURE_AGI_VERSION=local\n"
                )
                apps = ("futureagi/standalone:local", "futureagi/future-agi:local")
                result = self.install(
                    "--skip-sandbox-profile",
                    *flags,
                    images=(EE_IMAGE, CONSOLE_IMAGE, *apps),
                    shell={"FAKE_BUILDS": "1"},
                )
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertTrue([c for c in self.docker_calls() if "up" in c])
                self.assertIn(".env lists Omega from here on", self.output)
                self.assertNotIn("Nothing was started", self.output)
                self.assertIn("docker-compose.omega.", self.settings()["COMPOSE_FILE"])
                self.assertTrue(self.reads_the_stack(), self.output)

    def test_a_variable_in_the_list_of_files_is_read_as_compose_does(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        home = self.checkout / "home"
        home.mkdir()
        (home / "mine.yml").write_text("services: {}\n")
        shell = {"HOME": str(home)}
        text = "COMPOSE_FILE=docker-compose.yml:${HOME}/mine.yml\n"
        self.env_file.write_text(text)
        result = self.install("--no-up", images=images, shell=shell)
        # Written with the overlay it would be plain text.
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("write the full path instead", self.output)
        self.assertEqual(self.env_file.read_text(), text)
        self.env_file.write_text(text.replace("mine.yml", f"mine.yml:{STANDALONE_OVERLAY}"))
        for flags in ((), (), ("--force",)):
            result = self.install("--no-up", *flags, images=images, shell=shell)
            self.assertEqual(result.returncode, 0, self.output)
            self.assertIn("${HOME}/mine.yml", self.settings()["COMPOSE_FILE"])

    def test_what_compose_says_comes_without_the_values_of_env(self) -> None:
        override = self.checkout / "docker-compose.override.yml"
        for line, shown in (
            ("DB_PASSWORD=hunter-22", "invalid hostPort: (the value of DB_PASSWORD)"),
            ("export DB_PASSWORD='hunter-22' # old", "(the value of DB_PASSWORD)"),
            ("MINE=hunter-22-hunter-22", "invalid hostPort: (the value of MINE)"),
            (
                "WEB_PORT=http",
                "invalid hostPort (its value is not shown here, "
                "`docker compose config --quiet` shows it)",
            ),
            ('DB_PASSWORD="hunter #two"', "(the value of DB_PASSWORD)"),
            ('DB_PASSWORD="hunter  two"', "(the value of DB_PASSWORD)"),
            ('DB_PASSWORD="hunter\\\\two"', "(the value of DB_PASSWORD)"),
            ("DB_PASSWORD: hunter-22", "(the value of DB_PASSWORD)"),
            # Only a piece of it, and one that only the shell has.
            ("DB_PASSWORD=aa:hunter:bb", "IP address (its value is not shown here"),
            ("export SHELL_TOKEN=", "(the value of SHELL_TOKEN)"),
            ("export SHELL_NAME=", "invalid hostPort: (the value of SHELL_NAME)"),
        ):
            with self.subTest(line=line):
                name = re.split("[=:]", line.removeprefix("export "))[0]
                kind = "address" if "aa:" in line else "port"
                override.write_text(f"# {kind} ${{{name}}}\n")
                self.env_file.write_text(f"{line}\n")
                before = set(self.checkout.glob("install-*.log"))
                # A long value is hidden whatever its setting is called.
                value = "hunter-22-hunter-22" if name == "SHELL_NAME" else "hunter-22"
                shell = {name: value} if line.startswith("export") else {}
                result = self.install(
                    "--no-up", images=(EE_IMAGE, CONSOLE_IMAGE), shell=shell
                )
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn(shown, self.output)
                logs = set(self.checkout.glob("install-*.log")) - before
                for text in (self.output, *(log.read_text() for log in logs)):
                    self.assertNotIn("hunter", text)

    def test_a_stack_only_the_installer_cannot_read_is_no_fault(self) -> None:
        result = self.install(
            "--no-up",
            images=(EE_IMAGE, CONSOLE_IMAGE),
            shell={"FAKE_ODD_CONFIG": "1"},
        )
        self.assertEqual(result.returncode, 0, self.output)
        self.assertTrue(self.settings().get("COMPOSE_FILE"))

    def test_keys_that_do_not_fit_are_named_before_anything_changes(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        script = "services/omega-gateway/scripts/init-keys.sh"
        for folder in ("mine", "other"):
            made = self.run_script(script, str(self.checkout / folder), "prod-1")
            self.assertEqual(made.returncode, 0, self.output)
        own = dict(
            line.split("=", 1)
            for line in made.stdout.replace("/other/", "/mine/").split()
        )
        public = Path(own["OMEGA_ASSERTION_JWKS_FILE"])
        key = json.loads(public.read_text())["keys"][0]
        events, signing = (
            "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID",
            "OMEGA_SQUAD_DELEGATION_KEY_ID",
        )
        for change, said in (
            ({}, ""),
            ({events: None}, f"{events} (default: selfhost-1) names no key"),
            ({events: "prod"}, f"{events} (default: selfhost-1) names no key"),
            ({signing: "prod-10"}, f"{signing} (default: selfhost-1) names no key"),
            (
                {
                    "OMEGA_ISSUER_PRIVATE_KEY_PATH": str(
                        self.checkout / "other/issuer.pem"
                    )
                },
                "are not the two halves of one key",
            ),
        ):
            with self.subTest(change=change):
                lines = {**own, **change}
                text = "".join(f"{k}={v}\n" for k, v in lines.items() if v is not None)
                self.env_file.write_text(text)
                result = self.install("--no-up", images=images)
                self.assertEqual(result.returncode != 0, bool(said), self.output)
                self.assertIn(said, self.output)
                if said:
                    self.assertEqual(self.env_file.read_text(), text)
        # Other tools write the same key with spaces, padding or a zero in front.
        half = base64.urlsafe_b64decode(key["n"] + "=" * (-len(key["n"]) % 4))
        own[signing] = "prod/1 of us"
        for n in (base64.b64encode(half), base64.urlsafe_b64encode(b"\0" + half)):
            with self.subTest(n=len(n)):
                other = {**key, "kid": own[signing], "n": n.decode()}
                public.write_text(json.dumps({"keys": [other]}, indent=1))
                self.env_file.write_text("".join(f"{k}={v}\n" for k, v in own.items()))
                result = self.install("--no-up", images=images)
                self.assertEqual(result.returncode, 0, self.output)
        public.write_text(json.dumps({"keys": [{**key, "d": "made-up"}]}, indent=1))
        self.env_file.write_text(text)
        result = self.install("--no-up", images=images)
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("holds a private key", self.output)
        self.assertNotIn("made-up", self.output)
        self.assertEqual(self.env_file.read_text(), text)

    def test_a_key_file_openssl_cannot_read_is_named(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        script = "services/omega-gateway/scripts/init-keys.sh"
        made = self.run_script(script, str(self.checkout / "mine"))
        self.assertEqual(made.returncode, 0, self.output)
        self.env_file.write_text(made.stdout)
        private = self.checkout / "mine/issuer.pem"
        for kind in (
            ("-algorithm", "ed25519"),
            ("-algorithm", "RSA", "-aes256", "-pass", "pass:made-up"),
        ):
            with self.subTest(kind=kind):
                private.unlink()
                subprocess.run(
                    ["openssl", "genpkey", *kind, "-out", str(private)],
                    check=True,
                    capture_output=True,
                )
                result = self.install("--no-up", images=images)
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn("not an RSA private key without a password", self.output)
                self.assertEqual(self.env_file.read_text(), made.stdout)

    def test_an_openssl_that_cannot_answer_does_not_stop_the_run(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        (self.shims / "openssl").write_text("#!/bin/sh\nexit 127\n")
        (self.shims / "openssl").chmod(0o700)
        result = self.install("--no-up", images=images)
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn("so the installer cannot check the key", self.output)
        self.assertNotIn("not an RSA private key", self.output)

    def test_a_key_file_with_escaped_signs_goes_on(self) -> None:
        script = "services/omega-gateway/scripts/init-keys.sh"
        made = self.run_script(script, str(self.checkout / "mine"), "team-a")
        self.assertEqual(made.returncode, 0, self.output)
        self.env_file.write_text(made.stdout)
        public = self.checkout / "mine/issuer.jwks.json"
        public.write_text(public.read_text().replace("team-a", "team\\u002da"))
        result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn('the installer cannot check the "kid"', self.output)

    def test_an_update_goes_on_with_keys_that_do_not_fit(self) -> None:
        # Future AGI works without Omega.
        images = (EE_IMAGE, CONSOLE_IMAGE)
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        with self.env_file.open("a") as env:
            env.write("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID=gone\n")
        result = self.run_script("./bin/install", "-y", "--no-up", images=images)
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID (default", self.output)

    def test_only_the_name_of_a_key_reaches_the_settings(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        folder = self.checkout / ".futureagi-omega"
        script = "services/omega-gateway/scripts/init-keys.sh"
        self.assertEqual(self.run_script(script).returncode, 0)
        file = folder / "host-events-secrets.json"
        entry = json.loads(file.read_text())["keys"][0]
        turned = {"keyId": entry["secret"], "secret": entry["keyId"]}
        file.write_text(json.dumps({"keys": [turned]}))
        result = self.install("--no-up", images=images)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("in each other's place", self.output)
        self.assertNotIn(entry["secret"], self.output)
        self.assertFalse(self.env_file.exists())
        file.write_text(json.dumps({"keys": [{**entry, "keyId": "prod-1"}]}))
        self.env_file.write_text("")
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        self.assertEqual(self.settings()["OMEGA_GATEWAY_HOST_EVENTS_KEY_ID"], "prod-1")

    def test_a_key_name_without_its_file_is_named(self) -> None:
        self.env_file.write_text("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID=prod-1\n")
        result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("KEY_ID names another key than the one in", self.output)
        self.assertFalse(self.settings().get("COMPOSE_FILE"))
        result = self.install("--no-up", "--force", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn("KEY_ID names another key than the one in", self.output)
        self.assertTrue(self.settings().get("COMPOSE_FILE"))

    def test_a_release_without_the_sign_in_is_named_before_anything_changes(
        self,
    ) -> None:
        omega = (EE_IMAGE, CONSOLE_IMAGE)
        old = "futureagi/standalone:v0.1.0 futureagi/future-agi:v0.1.0"
        self.env_file.write_text("FUTURE_AGI_VERSION=v0.1.0\n")
        before = self.env_file.read_bytes()
        for flags, image, here in (
            ((), "futureagi/standalone:v0.1.0", True),
            (("--distributed",), "futureagi/future-agi:v0.1.0", True),
            # Not on this machine yet: pulled first, then looked at.
            ((), "futureagi/standalone:v0.1.0", False),
        ):
            with self.subTest(flags=flags, here=here):
                result = self.install(
                    *flags,
                    images=(*omega, image) if here else omega,
                    registry="" if here else image,
                    old=old,
                )
                self.assertNotEqual(result.returncode, 0)
                said = self.last_line_with(image)
                self.assertIn("no sign-in for Omega", said)
                self.assertIn("--from-source", said)
                self.assertIn("FUTURE_AGI_VERSION", said)
                self.assertEqual(self.env_file.read_bytes(), before)
        # Built from this checkout, the version in .env does not count.
        self.install("--from-source", images=omega, old=old)
        self.assertIn("Omega can be added", self.output)

    def test_an_install_with_omega_goes_on_with_an_older_release(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE, "futureagi/standalone:v0.1.0")
        self.env_file.write_text("FUTURE_AGI_VERSION=v0.1.0\n")
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        result = self.run_script(
            "./bin/install", "-y", "--no-up", images=images, old=images[-1]
        )
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn("no sign-in for Omega", self.output)

    def test_the_release_looked_at_is_the_one_compose_would_run(self) -> None:
        for flags, file, name in (
            ((), "docker-compose.yml", "standalone"),
            (("--distributed",), "docker-compose.distributed.yml", "future-agi"),
        ):
            with self.subTest(flags=flags):
                text = (self.checkout / file).read_text()
                default = re.search(
                    rf"futureagi/{name}:\$\{{FUTURE_AGI_VERSION:-([^}}]+)\}}", text
                )[1]
                image = f"futureagi/{name}:{default}"
                self.install(
                    *flags, images=(EE_IMAGE, CONSOLE_IMAGE), registry=image, old=image
                )
                self.assertIn(["pull", "--quiet", image], self.docker_calls())
                self.assertIn(f"{image} has no sign-in for Omega", self.output)
                self.assertFalse(self.env_file.exists())

    def test_a_key_file_may_be_named_as_compose_reads_it(self) -> None:
        (self.checkout / "secrets.json").write_text(
            '{"keys": [{"keyId": "selfhost-1"}]}'
        )
        for value, said in (
            ("./secrets.json", ""),
            ("../future-agi/secrets.json", ""),
            (str(self.checkout / "secrets.json"), ""),
            # Quoted, with a note behind it.
            ('"./secrets.json" # mine', ""),
            ("./not-there.json", "names a file that is missing"),
            # Compose takes this one for the name of a volume, unlike `.keys/...`.
            ("secrets.json", "has to be an absolute path"),
        ):
            with self.subTest(value=value):
                self.env_file.write_text(f"OMEGA_HOST_EVENTS_SECRETS_FILE={value}\n")
                result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
                self.assertEqual(result.returncode != 0, bool(said), self.output)
                self.assertIn(said, self.output)

    def test_a_setting_compose_accepts_does_not_stop_an_update(self) -> None:
        home = self.checkout.parent / "home"
        (home / "console").mkdir(parents=True)
        (home / "console/console.html").write_text("<!doctype html>")
        # With a Console build of its own, so that setting is read as well.
        self.env_file.write_text(f"OMEGA_CONSOLE_STATIC_DIR={home}/console\n")
        result = self.install("--no-up", images=(EE_IMAGE,))
        self.assertEqual(result.returncode, 0, self.output)
        installed = self.env_file.read_text()
        self.assertIn("COMPOSE_PROFILES=omega,omega-ee\n", installed)
        for line in (
            "OMEGA_HOST_EVENTS_SECRETS_FILE=.futureagi-omega/host-events-secrets.json",
            "OMEGA_CONSOLE_STATIC_DIR=~/console",
            "OMEGA_CONSOLE_STATIC_DIR=${HOME}/console",
            "OMEGA_EE_IMAGE=${MY_REGISTRY}/omega-ee:local",
            "OMEGA_ASSERTION_ISSUER=${MY_ISSUER}",
            "OMEGA_ALLOWED_ORIGINS=http://${MY_LAN}:3000",
            # Named, but Future AGI is updated.
            "OMEGA_ALLOWED_ORIGINS=https://192.0.2.256:3000",
            "OMEGA_ALLOWED_ORIGINS=https://ai.example.com:web",
            "OMEGA_ASSERTION_ISSUER=https://ai.example.com/omega?tenant=1",
        ):
            with self.subTest(line=line):
                # The last line for a setting is the one that counts.
                self.env_file.write_text(f"{installed}\n{line}\n")
                result = self.run_script(
                    "./bin/install",
                    "-y",
                    "--no-up",
                    images=(EE_IMAGE,),
                    shell={"HOME": str(home)},
                )
                self.assertEqual(result.returncode, 0, self.output)
                self.assertIn("Omega can be added", self.output)

    def test_what_a_setting_holds_is_not_printed(self) -> None:
        # The output is kept in the install log.
        secret = os.urandom(32).hex()
        for name in (
            "OMEGA_HOST_EVENTS_SECRETS_FILE",
            "OMEGA_CONSOLE_STATIC_DIR",
            "OMEGA_ALLOWED_ORIGINS",
            "OMEGA_REMOTE_BASE_URL",
            "OMEGA_ASSERTION_ISSUER",
        ):
            with self.subTest(setting=name):
                self.env_file.write_text(f"{name}={secret}\n")
                result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{name} has to ", self.output)
                self.assertFalse(secret in self.output, "the value is in the output")
        for name in (
            "OMEGA_HOST_EVENTS_SECRETS_FILE",
            "OMEGA_CONSOLE_STATIC_DIR",
            "OMEGA_EE_IMAGE",
        ):
            for value in (f"/{secret}", f"./{secret}", f"{secret}:1", f"{secret}/a:1"):
                if name != "OMEGA_EE_IMAGE" and not value.startswith(("/", ".")):
                    continue
                for flags in ((), ("--no-up",)):
                    with self.subTest(setting=name, value=value[:1], flags=flags):
                        self.env_file.write_text(f"{name}={value}\n")
                        self.install(*flags, images=(CONSOLE_IMAGE,))
                        self.assertIn(name, self.output)
                        self.assertFalse(secret in self.output, "the value is there")

    def test_force_goes_on_and_does_not_say_that_nothing_changed(self) -> None:
        self.env_file.write_text("OMEGA_ASSERTION_ISSUER=http://localhost/omega\n")
        result = self.install("--no-up", "--force", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn("OMEGA_ASSERTION_ISSUER has to start with https", self.output)
        self.assertIn("because of --force", self.output)
        self.assertNotIn("Nothing was changed", self.output)
        self.assertIn(STANDALONE_OVERLAY, self.settings()["COMPOSE_FILE"])

    def test_half_a_key_pair_is_refused(self) -> None:
        key = self.checkout / "own.json"
        key.write_text("{}")
        for setting, other in (
            ("OMEGA_ASSERTION_JWKS_FILE", "OMEGA_ISSUER_PRIVATE_KEY_PATH"),
            ("OMEGA_ISSUER_PRIVATE_KEY_PATH", "OMEGA_ASSERTION_JWKS_FILE"),
        ):
            with self.subTest(setting=setting):
                self.env_file.write_text(f"{setting}={key}\n")
                result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{other} is empty", self.output)

    def test_a_signing_key_the_installer_cannot_see_is_left_to_its_owner(self) -> None:
        public = self.checkout / "own.json"
        public.write_text("{}")
        own = f"OMEGA_ASSERTION_JWKS_FILE={public}\n"
        remote = "OMEGA_REMOTE_BASE_URL=https://omega.example.com\n"
        self.env_file.write_text(own + remote)
        self.assertNotEqual(self.install("--no-up", images=(CONSOLE_IMAGE,)).returncode, 0)
        self.assertIn("OMEGA_ISSUER_PRIVATE_KEY_PATH is empty", self.output)
        # The Omega EE elsewhere trusts the public keys it has.
        self.assertNotIn("the installer makes a pair", self.output)
        override = self.checkout / "docker-compose.override.yml"
        name = "OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE"
        left_out = "COMPOSE_FILE=docker-compose.yml\n"
        for text, listed, goes_on, warned in (
            (f"services: {{app: {{environment: {{{name}: /k}}}}}}\n", "", True, False),
            # The installer does not read that file.
            ("services: {app: {env_file: own.env}}\n", "", True, True),
            # A comment, and a file that is not in the stack, give no key.
            (f"services: {{}}\n# {name}: /k\n#env_file: x\n", "", False, False),
            (f"services: {{app: {{environment: {{{name}: /k}}}}}}\n", left_out, False, False),
        ):
            with self.subTest(text=text, listed=listed):
                override.write_text(text)
                self.env_file.write_text(own + remote + listed)
                result = self.install("--no-up", images=(CONSOLE_IMAGE,))
                self.assertEqual(result.returncode == 0, goes_on, self.output)
                self.assertEqual("If no env_file of" in self.output, warned)

    @unittest.skipIf(os.geteuid() == 0, "root can look into every folder")
    def test_a_file_in_a_folder_closed_to_you_is_not_called_missing(self) -> None:
        folder = self.checkout.parent / "closed"
        folder.mkdir(mode=0o000)
        self.addCleanup(folder.chmod, 0o700)
        for name in ("secrets.json", "deeper/secrets.json"):
            with self.subTest(name=name):
                self.env_file.write_text(
                    f"OMEGA_HOST_EVENTS_SECRETS_FILE={folder}/{name}\n"
                )
                result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
                self.assertEqual(result.returncode, 0, self.output)
                self.assertIn("a folder you cannot look into", self.output)

    # ---- a run that can ----

    def test_a_clean_checkout_with_the_images_gets_everything_it_needs(self) -> None:
        for flags, base, overlay in (
            ((), "docker-compose.yml", STANDALONE_OVERLAY),
            (("--distributed",), "docker-compose.distributed.yml", DISTRIBUTED_OVERLAY),
        ):
            with self.subTest(flags=flags):
                self.env_file.unlink(missing_ok=True)
                result = self.install(
                    "--no-up", *flags, images=(EE_IMAGE, CONSOLE_IMAGE)
                )
                self.assertEqual(result.returncode, 0, self.output)
                settings = self.settings()
                self.assertEqual(settings["COMPOSE_FILE"], f"{base}:{overlay}")
                self.assertEqual(
                    settings["COMPOSE_PROFILES"], "omega,omega-console-bundle,omega-ee"
                )
                self.assertEqual(
                    settings["OMEGA_REMOTE_BASE_URL"], "http://omega-ee:8787"
                )
                for name in KEY_SETTINGS:
                    self.assertGreater(Path(settings[name]).stat().st_size, 0, name)
                for name in ("OMEGA_OS_API_KEY", "OMEGA_EE_INTERNAL_TOKEN"):
                    self.assertRegex(settings[name], r"^[0-9a-f]{64}$")
                    self.assertNotIn(settings[name], self.output)
                # The gateway's ports are looked at like the others.
                self.assertIn("OMEGA_GATEWAY_PORT=", self.output)
                self.assertIn("OMEGA_CONSOLE_PORT=", self.output)

    def test_a_second_run_keeps_keys_and_settings(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        before = self.settings()
        keys = {
            file.name: file.read_bytes()
            for file in (self.checkout / ".futureagi-omega").iterdir()
        }
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        self.assertEqual(self.settings(), before)
        for name, content in keys.items():
            self.assertEqual(
                (self.checkout / ".futureagi-omega" / name).read_bytes(), content
            )

    def test_a_purge_takes_the_key_files_along(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        keys = self.checkout / ".futureagi-omega"
        self.run_script("./bin/uninstall", "-y")
        self.assertTrue(keys.is_dir(), self.output)
        self.run_script("./bin/uninstall", "--purge", "-y")
        self.assertFalse(keys.exists(), self.output)
        self.assertFalse(self.env_file.exists(), self.output)

    def test_settings_an_earlier_release_left_half_done_are_completed(self) -> None:
        # It recorded the overlay before it looked for the files the overlay
        # needs; from then on every docker compose command stopped.
        self.env_file.write_text(
            f"COMPOSE_FILE=docker-compose.yml:{STANDALONE_OVERLAY}\n"
            "COMPOSE_PROFILES=omega,omega-console-bundle,omega-ee\n"
            "OMEGA_REMOTE_BASE_URL=http://omega-ee:8787\n"
        )
        result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertEqual(result.returncode, 0, self.output)
        settings = self.settings()
        for name in KEY_SETTINGS:
            self.assertTrue(Path(settings[name]).is_file(), name)

    def test_an_omega_ee_and_a_console_build_of_your_own_need_no_image(self) -> None:
        console = self.checkout / "console-build"
        console.mkdir()
        (console / "console.html").write_text("<!doctype html>")
        self.env_file.write_text(
            "OMEGA_REMOTE_BASE_URL=https://omega.example.com\n"
            f"OMEGA_CONSOLE_STATIC_DIR={console}\n"
        )
        result = self.install("--no-up")
        self.assertEqual(result.returncode, 0, self.output)
        settings = self.settings()
        self.assertEqual(settings["COMPOSE_PROFILES"], "omega")
        self.assertEqual(settings["OMEGA_REMOTE_BASE_URL"], "https://omega.example.com")
        # That server has its own operator key; an invented one would not fit.
        self.assertNotIn("OMEGA_OS_API_KEY", settings)

    def test_an_image_in_a_registry_is_pulled_before_anything_changes(self) -> None:
        image = "registry.example/omega-ee:1.2.3"
        self.env_file.write_text(f"OMEGA_EE_IMAGE={image}\n")
        before = self.env_file.read_bytes()
        # The Console image is still missing, so the run stops there.
        result = self.install(registry=image)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(["pull", "--quiet", image], self.docker_calls())
        self.assertNotIn(f"cannot pull {image}", self.output)
        self.assertEqual(self.env_file.read_bytes(), before)

    # ---- docker-compose.override.yml ----

    def test_an_override_file_goes_last_into_the_setting_written(self) -> None:
        (self.checkout / "docker-compose.override.yml").write_text("services: {}\n")
        result = self.install("--no-up", images=(EE_IMAGE, CONSOLE_IMAGE))
        self.assertEqual(result.returncode, 0, self.output)
        self.assertEqual(
            self.settings()["COMPOSE_FILE"],
            f"docker-compose.yml:{STANDALONE_OVERLAY}:docker-compose.override.yml",
        )

    def test_without_omega_an_override_file_goes_along_as_well(self) -> None:
        # COMPOSE_FILE in the shell is gone in the next one: .env has to have it.
        override = self.checkout / "docker-compose.override.yml"
        distributed = "docker-compose.distributed.yml"
        # What marks an older Distributed install that recorded no COMPOSE_FILE.
        volume = "futureagi_minio-data"
        for has_override in (True, False):
            override.unlink(missing_ok=True)
            if has_override:
                override.write_text("services: {}\n")
            both = f"{distributed}:docker-compose.override.yml"
            shells = (None, both, f"{distributed}:./docker-compose.override.yml")
            for shell in shells if has_override else (None, distributed):
                for update in (False, True):
                    with self.subTest(
                        has_override=has_override, shell=shell, update=update
                    ):
                        if not update:
                            self.env_file.unlink(missing_ok=True)
                        else:
                            lines = self.env_file.read_text().splitlines(keepends=True)
                            self.env_file.write_text(
                                "".join(
                                    line
                                    for line in lines
                                    if not line.startswith("COMPOSE_FILE=")
                                )
                            )
                        result = self.run_script(
                            "./bin/install",
                            *(() if update else ("--distributed",)),
                            "-y",
                            "--no-up",
                            volumes=volume if update else "",
                            shell={"COMPOSE_FILE": shell} if shell else {},
                        )
                        self.assertEqual(result.returncode, 0, self.output)
                        self.assertEqual(
                            self.settings()["COMPOSE_FILE"],
                            both if has_override else distributed,
                        )
                        self.assertNotIn("is NOT used", self.output)

    def test_an_override_file_in_the_shell_goes_along_with_omega(self) -> None:
        (self.checkout / "docker-compose.override.yml").write_text("services: {}\n")
        files = f"docker-compose.yml:{STANDALONE_OVERLAY}:docker-compose.override.yml"
        result = self.install(
            "--no-up",
            images=(EE_IMAGE, CONSOLE_IMAGE),
            shell={"COMPOSE_FILE": files},
        )
        self.assertEqual(result.returncode, 0, self.output)
        self.assertEqual(self.settings()["COMPOSE_FILE"], files)

    def test_a_list_with_another_separator_is_read(self) -> None:
        (self.checkout / "docker-compose.override.yml").write_text("services: {}\n")
        for listed, said in (
            ("docker-compose.yml,docker-compose.override.yml", ""),
            (
                "docker-compose.yml",
                "set COMPOSE_FILE=docker-compose.yml,docker-compose.override.yml in",
            ),
        ):
            with self.subTest(listed=listed):
                self.env_file.write_text(
                    f"COMPOSE_PATH_SEPARATOR=,\nCOMPOSE_FILE={listed}\n"
                )
                result = self.run_script("./bin/install", "-y", "--no-up")
                self.assertEqual(result.returncode, 0, self.output)
                self.assertEqual("is NOT used" in self.output, bool(said))
                self.assertIn(said, self.output)

    def test_omega_is_added_with_the_separator_of_the_install(self) -> None:
        for name in ("docker-compose.override.yml", "mine.yml"):
            (self.checkout / name).write_text("services: {}\n")
        for listed, flags, wanted in (
            ("", (), f"docker-compose.yml,{STANDALONE_OVERLAY},docker-compose.override.yml"),
            (
                "COMPOSE_FILE=docker-compose.yml,mine.yml\n",
                ("--distributed",),
                f"docker-compose.distributed.yml,mine.yml,{DISTRIBUTED_OVERLAY}",
            ),
        ):
            with self.subTest(listed=listed):
                self.env_file.write_text(f"COMPOSE_PATH_SEPARATOR=,\n{listed}")
                result = self.install(
                    "--no-up", *flags, images=(EE_IMAGE, CONSOLE_IMAGE)
                )
                self.assertEqual(result.returncode, 0, self.output)
                self.assertEqual(self.settings()["COMPOSE_FILE"], wanted)

    def test_a_separator_of_the_shell_is_written_down_with_the_list(self) -> None:
        shell = {"COMPOSE_PATH_SEPARATOR": ","}
        images = (EE_IMAGE, CONSOLE_IMAGE)
        result = self.install("--no-up", images=images, shell=shell)
        self.assertEqual(result.returncode, 0, self.output)
        settings = self.settings()
        self.assertEqual(
            settings["COMPOSE_FILE"], f"docker-compose.yml,{STANDALONE_OVERLAY}"
        )
        # A shell without it reads the same stack.
        self.assertEqual(settings["COMPOSE_PATH_SEPARATOR"], ",")
        result = self.install("--no-up", images=images)
        self.assertEqual(result.returncode, 0, self.output)
        self.assertEqual(self.settings(), settings)

    def test_files_only_the_shell_names_are_not_lost(self) -> None:
        (self.checkout / "mine.yml").write_text("services: {}\n")
        images = (EE_IMAGE, CONSOLE_IMAGE)
        for recorded, shell, wanted in (
            ("", "docker-compose.yml:mine.yml", "docker-compose.yml:mine.yml"),
            ("docker-compose.yml:a.yml", "docker-compose.yml:mine.yml:a.yml",
             "docker-compose.yml:a.yml:mine.yml"),
            ("docker-compose.yml:mine.yml", "docker-compose.yml:mine.yml", ""),
            ("", "docker-compose.yml:docker-compose.override.yml", ""),
        ):
            with self.subTest(recorded=recorded, shell=shell):
                self.env_file.write_text(f"COMPOSE_FILE={recorded}\n")
                result = self.install("--no-up", images=images, shell={"COMPOSE_FILE": shell})
                self.assertNotEqual(result.returncode, 0, self.output)
                self.assertIn("Run: unset COMPOSE_FILE", self.output)
                self.assertEqual("first set COMPOSE_FILE=" in self.output, bool(wanted))
                if wanted:
                    self.assertIn(f"first set COMPOSE_FILE={wanted} in .env.", self.output)

    def test_an_update_says_when_the_shell_leaves_omega_out(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        said = "Omega, or a part of it, is not in the stack of this run"
        shells = (
            {"COMPOSE_FILE": "docker-compose.yml"},
            {"COMPOSE_PROFILES": "extra"},
            {"COMPOSE_PROFILES": "omega"},
        )
        for shell in shells:
            result = self.run_script("./bin/install", "-y", "--no-up", shell=shell)
            self.assertEqual(result.returncode, 0, self.output)
            self.assertNotIn("Omega", self.output)
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        for shell in ({}, {"COMPOSE_PROFILES": "*"}, *shells):
            with self.subTest(shell=shell):
                result = self.run_script(
                    "./bin/install", "-y", "--no-up", images=images, shell=shell
                )
                self.assertEqual(result.returncode, 0, self.output)
                self.assertEqual(said in self.output, shell in shells, self.output)

    def test_an_override_file_added_later_is_named_as_not_used(self) -> None:
        images = (EE_IMAGE, CONSOLE_IMAGE)
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        recorded = self.settings()["COMPOSE_FILE"]
        (self.checkout / "docker-compose.override.yml").write_text("services: {}\n")
        self.assertEqual(self.install("--no-up", images=images).returncode, 0)
        self.assertEqual(self.settings()["COMPOSE_FILE"], recorded)
        self.assertIn("docker-compose.override.yml is NOT used", self.output)
        self.assertIn(
            f"COMPOSE_FILE={recorded}:docker-compose.override.yml", self.output
        )

    def test_an_override_file_left_out_before_stays_out(self) -> None:
        # The other stack gets a new setting; the choice stays the customer's.
        (self.checkout / "docker-compose.override.yml").write_text("services: {}\n")
        self.env_file.write_text("COMPOSE_FILE=docker-compose.yml\n")
        result = self.install(
            "--no-up", "--distributed", images=(EE_IMAGE, CONSOLE_IMAGE)
        )
        self.assertEqual(result.returncode, 0, self.output)
        self.assertEqual(
            self.settings()["COMPOSE_FILE"],
            f"docker-compose.distributed.yml:{DISTRIBUTED_OVERLAY}",
        )
        self.assertIn("docker-compose.override.yml is NOT used", self.output)

    def test_an_override_file_that_is_used_is_not_called_unused(self) -> None:
        (self.checkout / "docker-compose.override.yml").write_text("services: {}\n")
        files = f"docker-compose.yml:{STANDALONE_OVERLAY}"
        for name in (
            "docker-compose.override.yml",
            "./docker-compose.override.yml",
            f"{self.checkout}/docker-compose.override.yml",
        ):
            for where in (".env", "shell"):
                with self.subTest(name=name, where=where):
                    setting = f"{files}:{name}"
                    self.env_file.write_text(
                        f"COMPOSE_FILE={setting if where == '.env' else files}\n"
                    )
                    result = self.install(
                        "--no-up",
                        images=(EE_IMAGE, CONSOLE_IMAGE),
                        shell={"COMPOSE_FILE": setting} if where == "shell" else {},
                    )
                    self.assertEqual(result.returncode, 0, self.output)
                    self.assertNotIn("is NOT used", self.output)


HEALTHY = "id|running|0|0|healthy|now"
DONE = "id|exited|0|0|none|now"

# Runs omega_wait_ready and omega_summary with given container states.
WAIT_SCRIPT = """\
set -eEuo pipefail
trap 'echo ERR-TRAP; exit 9' ERR
cd "$1"
. "$2/bin/lib/env.sh"; . "$2/bin/lib/images.sh"; . "$2/bin/lib/secrets.sh"
. "$2/bin/lib/omega.sh"
BOLD="" DIM="" YELLOW="" RESET="" WITH_OMEGA=1 NO_UP=0
step() { echo "STEP $*"; }; ok() { echo "OK $*"; }; warn() { echo "WARN $*"; }; say() { echo "$*"; }
install_retry_command() { printf './bin/install --with-omega'; }
sleep() { :; }
compose() {
  if [[ "$1" == logs ]]; then printf '%s\\n' "$LOG"; else printf '%s\\n' "$READYZ"; fi
}
DC=compose
compose_service_snapshot() {
  case "$1" in
    omega-keys-init) printf '%s' "$KEYS" ;;
    omega-ee) printf '%s' "$SERVER" ;;
    omega-gateway) printf '%s' "$GATEWAY" ;;
    *) printf '%s' "$APP" ;;
  esac
}
if [[ -n "${AFTER_UP:-}" ]]; then
  if omega_is_all_that_failed 1; then echo GOES-ON; else echo STOPS; fi
  exit 0
fi
omega_wait_ready 1
omega_summary http://localhost:3000
echo "STATE $OMEGA_STATE"
"""


class OmegaReadinessTests(unittest.TestCase):
    def wait(self, settings: str = "", **states: str) -> str:
        with tempfile.TemporaryDirectory(prefix="omega-wait-") as tmp:
            (Path(tmp) / ".env").write_text(
                f"COMPOSE_PROFILES=omega,omega-ee\n{settings}"
            )
            result = subprocess.run(
                ["/bin/bash", "-c", WAIT_SCRIPT, "-", tmp, str(ROOT)],
                env={
                    "PATH": os.environ["PATH"],
                    "KEYS": DONE,
                    "SERVER": HEALTHY,
                    "GATEWAY": HEALTHY,
                    "READYZ": '{"ready":true}',
                    "APP": HEALTHY,
                    "LOG": "",
                    **states,
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_ready_only_when_the_gateway_reaches_everything(self) -> None:
        output = self.wait()
        self.assertIn("STATE ready", output)
        self.assertIn("http://localhost:3000/dashboard/console", output)

    def test_a_note_of_the_key_copy_is_repeated(self) -> None:
        note = "The secret in OMEGA_HOST_EVENTS_SECRETS_FILE has a space at its end."
        output = self.wait(LOG=note)
        self.assertIn("STATE ready", output)
        self.assertEqual(output.count(note), 2)  # at once and in the summary
        good = "The key files are in place."
        self.assertIn(good, (ROOT / "services/omega-gateway/scripts/copy-keys.mjs").read_text())
        self.assertNotIn(good, self.wait(LOG=good))

    def test_an_omega_nobody_can_open_says_why(self) -> None:
        script = (ROOT / "services/omega-gateway/scripts/copy-keys.mjs").read_text()
        start = "If you give Future AGI a signing key"
        self.assertIn(start, script)
        note = f"{start} of your own, nothing is to be done. If not, set X."
        output = self.wait(LOG=note, READYZ='{"ready":false,"checks":{"exchange":"fail"}}')
        self.assertIn("STATE down", output)
        self.assertIn(f"omega-keys-init says: {note}", output)
        # With a key of its own, Omega is ready and there is nothing to say.
        self.assertNotIn(start, self.wait(LOG=note))

    def test_a_server_that_keeps_stopping_is_named(self) -> None:
        # Up for a moment between two stops: Docker has no exit code then.
        output = self.wait(SERVER="id|running|0|4|starting|now")
        self.assertIn("omega-ee keeps stopping (4 restarts)", output)
        output = self.wait(SERVER="id|restarting|78|4|unhealthy|now")
        self.assertIn("STATE down", output)
        self.assertIn("omega-ee keeps stopping (4 restarts, exit code 78)", output)
        self.assertIn("ACTION REQUIRED", output)

    def test_a_failed_key_copy_is_named(self) -> None:
        output = self.wait(KEYS="id|exited|1|0|none|now")
        self.assertIn("STATE down", output)
        self.assertIn("omega-keys-init did not finish", output)

    def test_the_reason_a_service_gave_is_shown(self) -> None:
        refusal = (
            "The file in OMEGA_HOST_EVENTS_SECRETS_FILE has 1 key, and "
            "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID (default: selfhost-1) names none of them."
        )
        output = self.wait(KEYS="id|exited|1|0|none|now", LOG=refusal)
        self.assertIn(f"exit code 1). It says: {refusal}", output)
        # The line that says what is wrong, not the end of a stack trace.
        trace = (
            "starting\n\x1b[31mError: OMEGA_X_FILE is required\x1b[0m\n"
            "    at load (file:///app/main.js:1:2)\n  code: 'E_X'\n}\n\nNode.js v24.1.0"
        )
        output = self.wait(SERVER="id|restarting|78|4|unhealthy|now", LOG=trace)
        self.assertIn("It says: Error: OMEGA_X_FILE is required\n", output)
        # Nothing to say: no half sentence.
        output = self.wait(SERVER="id|restarting|78|4|unhealthy|now")
        self.assertNotIn("It says", output)

    def test_a_failed_start_goes_on_only_when_future_agi_runs(self) -> None:
        # Distributed waits for every service in one `up`, Omega's included.
        refused = "id|exited|1|0|none|now"
        for states, said in (
            ({"KEYS": refused}, "GOES-ON"),
            ({"SERVER": "id|restarting|78|4|unhealthy|now"}, "GOES-ON"),
            ({"KEYS": refused, "APP": "id|created|0|0|none|never"}, "STOPS"),
            ({"KEYS": refused, "APP": "id|running|0|0|unhealthy|now"}, "STOPS"),
            # Omega runs, so something else failed.
            ({}, "STOPS"),
        ):
            with self.subTest(states=states):
                self.assertEqual(self.wait(AFTER_UP="1", **states).split()[-1], said)

    def test_what_the_gateway_cannot_reach_is_shown(self) -> None:
        answer = '{"ready":false,"checks":{"exchange":"fail"}}'
        output = self.wait(READYZ=answer)
        self.assertIn("STATE down", output)
        self.assertIn(answer, output)
        self.assertIn("a release older than this checkout", output)

    def test_the_summary_says_when_chats_have_no_model(self) -> None:
        self.assertIn("OMEGA_EE_ARGS", self.wait())
        chosen = self.wait(settings="OMEGA_EE_ARGS=--backend openai --model m\n")
        self.assertNotIn("OMEGA_EE_ARGS", chosen)


if __name__ == "__main__":
    unittest.main()
