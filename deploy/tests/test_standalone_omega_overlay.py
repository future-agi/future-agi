"""The Omega server the self-host overlays start (deploy/docker-compose.omega.*.yml).

What each container is given is read from the configuration Compose renders for
a .env that names the key files, as a customer's does: the .env itself is an
env_file of the Omega containers, so every path in it reaches them too. The
omega-keys-init tests run that service for real and read the volumes it fills
back as the user of each container; they need Docker. The init-keys.sh tests
need openssl only."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INIT_KEYS = ROOT / "services/omega-gateway/scripts/init-keys.sh"

# (compose files, the services that run the app's code, the user they run as)
STACKS = (
    (
        ("docker-compose.yml", "deploy/docker-compose.omega.standalone.yml"),
        ("app",),
        10001,
    ),
    (
        (
            "docker-compose.distributed.yml",
            "deploy/docker-compose.omega.distributed.yml",
        ),
        ("backend", "worker", "worker-tasks-s"),
        1000,
    ),
)
PROFILES = ("omega", "omega-ee", "workers")

# What a customer's .env names, all of them paths on the host.
HOST_FILES = {
    "OMEGA_HOST_EVENTS_SECRETS_FILE": "/srv/omega/host-events-secrets.json",
    "OMEGA_ASSERTION_JWKS_FILE": "/srv/omega/issuer.jwks.json",
    "OMEGA_ISSUER_PRIVATE_KEY_PATH": "/srv/omega/issuer.pem",
    "OMEGA_GATEWAY_ROUTE_POLICY_FILE": "/srv/omega/route-policy.json",
}


def _clean_env() -> dict[str, str]:
    """The process environment without settings that would win over the .env."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OMEGA_", "COMPOSE_"))
    }


def _compose(project_dir: Path, files: tuple[str, ...], *args: str):
    command = ["docker", "compose", "--project-directory", str(project_dir)]
    for name in files:
        command += ["-f", str(ROOT / name)]
    return subprocess.run(
        [*command, *args],
        capture_output=True,
        text=True,
        check=False,
        env=_clean_env(),
        timeout=300,
    )


def _render(files: tuple[str, ...], settings: dict[str, str]) -> dict:
    with tempfile.TemporaryDirectory(prefix="omega-overlay-") as tmp:
        (Path(tmp) / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in settings.items())
        )
        profiles = [arg for name in PROFILES for arg in ("--profile", name)]
        result = _compose(Path(tmp), files, *profiles, "config", "--format", "json")
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)["services"]


def _mounts(service: dict) -> dict[str, dict]:
    return {volume["target"]: volume for volume in service.get("volumes", [])}


def _is_mounted(service: dict, path: str) -> bool:
    return any(
        path == target or path.startswith(f"{target}/") for target in _mounts(service)
    )


def _docker_ready() -> bool:
    return (
        shutil.which("docker") is not None
        and subprocess.run(
            ["docker", "info"], capture_output=True, check=False
        ).returncode
        == 0
    )


@unittest.skipUnless(shutil.which("docker"), "needs Docker Compose")
class OmegaServerConfigurationTests(unittest.TestCase):
    def test_omega_ee_is_given_no_file_it_cannot_read(self) -> None:
        # The image stops (exit 78) at any OMEGA_*_FILE it cannot read, and
        # env_file hands it every one .env names.
        settings = {
            **HOST_FILES,
            "OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE": "/srv/omega/own.pem",
            "OMEGA_HOST_EVENTS_SECRET_FILE": "/srv/omega/own-secret",
        }
        for files, _, _ in STACKS:
            server = _render(files, settings)["omega-ee"]
            named = {
                key: value
                for key, value in server["environment"].items()
                if re.fullmatch(r"OMEGA_\w+_FILE", key) and value
            }
            self.assertIn("OMEGA_HOST_EVENTS_SECRETS_FILE", named, files)
            for key, path in named.items():
                with self.subTest(files=files, setting=key):
                    self.assertTrue(_is_mounted(server, path), path)

    def test_omega_ee_lets_people_in_from_future_agi_and_serves_the_console(
        self,
    ) -> None:
        for files, _, _ in STACKS:
            with self.subTest(files=files):
                server = _render(files, HOST_FILES)["omega-ee"]
                env = server["environment"]
                self.assertEqual(env["OMEGA_ACCOUNTS"], "1")
                self.assertEqual(env["OMEGA_HOST_ASSERTIONS_ENABLED"], "1")
                self.assertTrue(
                    _is_mounted(server, env["OMEGA_HOST_ASSERTIONS_CONFIG"])
                )
                # With accounts on, the image serves no Console without it.
                self.assertEqual(env["OMEGA_WORKSPACE_TENANCY"], "per-caller")
                self.assertIn("omega-ee:8787", env["OMEGA_OS_ALLOWED_HOSTS"].split(","))

    def test_omega_ee_keeps_its_state_in_the_data_volume(self) -> None:
        for files, _, _ in STACKS:
            with self.subTest(files=files):
                server = _render(files, HOST_FILES)["omega-ee"]
                state = _mounts(server)[server["environment"]["OMEGA_OS_ROOT"]]
                self.assertEqual(state["source"], "omega_ee_data")
                self.assertFalse(state.get("read_only", False))

    def test_sandboxes_are_off_until_asked_for(self) -> None:
        # The service has no Docker engine: switched on, it does not start.
        names = (
            "OMEGA_WORKSPACE_SANDBOXES",
            "OMEGA_CONTAINER_SANDBOX",
            "OMEGA_WORKSPACE_SANDBOX_ALLOW_LOCAL",
        )
        for files, _, _ in STACKS:
            for wanted, extra in (("0", {}), ("1", dict.fromkeys(names, "1"))):
                with self.subTest(files=files, wanted=wanted):
                    env = _render(files, {**HOST_FILES, **extra})["omega-ee"][
                        "environment"
                    ]
                    self.assertEqual({env[name] for name in names}, {wanted})

    def test_the_chat_model_is_chosen_with_start_options(self) -> None:
        for files, _, _ in STACKS:
            with self.subTest(files=files):
                server = _render(files, HOST_FILES)["omega-ee"]
                self.assertFalse(server.get("command"))
                chosen = _render(
                    files,
                    {
                        **HOST_FILES,
                        "OMEGA_EE_ARGS": "--backend openai --model example-model",
                    },
                )["omega-ee"]
                self.assertEqual(
                    chosen["command"],
                    ["--backend", "openai", "--model", "example-model"],
                )
                # A model server on this machine.
                self.assertTrue(
                    any(
                        "host.docker.internal" in entry
                        for entry in server.get("extra_hosts", [])
                    )
                )

    def test_future_agi_signs_sessions_and_reports_removed_people(self) -> None:
        for files, app_services, _ in STACKS:
            services = _render(files, HOST_FILES)
            for name in app_services:
                with self.subTest(files=files, service=name):
                    service = services[name]
                    env = service["environment"]
                    self.assertEqual(
                        env["OMEGA_SQUAD_DELEGATION_ISSUER"],
                        services["omega-gateway"]["environment"][
                            "OMEGA_ASSERTION_ISSUER"
                        ],
                    )
                    self.assertEqual(
                        env["OMEGA_HOST_EVENTS_URL"], "http://omega-ee:8787/host/events"
                    )
                    for key in (
                        "OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE",
                        "OMEGA_HOST_EVENTS_SECRET_FILE",
                        "OMEGA_HOST_EVENTS_SECRETS_FILE",
                    ):
                        self.assertTrue(_is_mounted(service, env[key]), key)

    def test_an_omega_ee_elsewhere_gets_the_events_too(self) -> None:
        remote = "https://omega.example.com"
        for files, app_services, _ in STACKS:
            services = _render(files, {**HOST_FILES, "OMEGA_REMOTE_BASE_URL": remote})
            for name in app_services:
                with self.subTest(files=files, service=name):
                    self.assertEqual(
                        services[name]["environment"]["OMEGA_HOST_EVENTS_URL"],
                        f"{remote}/host/events",
                    )

    def test_a_plain_http_host_you_list_is_added_to_the_services_here(self) -> None:
        for files, app_services, _ in STACKS:
            for settings, listed in (
                ({}, set()),
                ({"OMEGA_GATEWAY_LOCAL_HOSTS": "192.0.2.10"}, {"192.0.2.10"}),
            ):
                with self.subTest(files=files, settings=settings):
                    env = _render(files, {**HOST_FILES, **settings})["omega-gateway"][
                        "environment"
                    ]
                    hosts = set(env["OMEGA_GATEWAY_LOCAL_HOSTS"].split(",")) - {""}
                    self.assertLessEqual(
                        {app_services[0], "omega-ee", "host.docker.internal"} | listed,
                        hosts,
                    )

    def test_only_the_key_copy_service_mounts_the_private_key(self) -> None:
        for files, _, _ in STACKS:
            holders = [
                name
                for name, service in _render(files, HOST_FILES).items()
                if any(
                    volume.get("source") == HOST_FILES["OMEGA_ISSUER_PRIVATE_KEY_PATH"]
                    for volume in service.get("volumes", [])
                )
            ]
            self.assertEqual(holders, ["omega-keys-init"], files)


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class InitKeysTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="omega-keys-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name) / "keys"

    def run_script(self, *args: str):
        return subprocess.run(
            ["bash", str(INIT_KEYS), *(args or (str(self.folder),))],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def test_makes_private_files_and_prints_the_settings_that_name_them(self) -> None:
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        settings = dict(line.split("=", 1) for line in result.stdout.splitlines())
        self.assertEqual(set(settings), set(HOST_FILES))
        for name, path in settings.items():
            self.assertTrue(Path(path).is_file(), name)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        for file in self.folder.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600, file.name)

        # No secret on the screen, or in the install log that copies it.
        keyring = json.loads((self.folder / "host-events-secrets.json").read_text())
        self.assertNotIn(keyring["keys"][0]["secret"], result.stdout + result.stderr)
        self.assertNotIn("PRIVATE KEY", result.stdout + result.stderr)

    def test_the_public_file_is_the_half_of_the_private_key(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        key = json.loads((self.folder / "issuer.jwks.json").read_text())["keys"][0]
        self.assertEqual(
            (key["kty"], key["alg"], key["kid"], key["e"]),
            ("RSA", "RS256", "selfhost-1", "AQAB"),
        )
        modulus = subprocess.run(
            [
                "openssl",
                "rsa",
                "-in",
                str(self.folder / "issuer.pem"),
                "-noout",
                "-modulus",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        number = base64.urlsafe_b64decode(key["n"] + "=" * (-len(key["n"]) % 4))
        self.assertEqual(f"Modulus={number.hex().upper()}", modulus)

    def test_a_second_run_changes_nothing(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        before = {file.name: file.read_bytes() for file in self.folder.iterdir()}
        self.assertEqual(self.run_script().returncode, 0)
        after = {file.name: file.read_bytes() for file in self.folder.iterdir()}
        self.assertEqual(before, after)

    def test_a_public_file_without_its_private_key_is_refused(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        (self.folder / "issuer.pem").unlink()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("put the private key back", result.stderr)
        self.assertFalse((self.folder / "issuer.pem").exists())


@unittest.skipUnless(
    _docker_ready() and shutil.which("openssl"), "needs Docker and openssl"
)
class KeyCopyTests(unittest.TestCase):
    """omega-keys-init, run for real on volumes of its own project."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="omega-copy-")
        self.addCleanup(temporary.cleanup)
        self.project_dir = Path(temporary.name)
        made = subprocess.run(
            ["bash", str(INIT_KEYS), str(self.project_dir / "keys")],
            capture_output=True,
            text=True,
            check=True,
        )
        self.settings = dict(line.split("=", 1) for line in made.stdout.splitlines())
        self.project = f"omega-copy-{uuid.uuid4().hex[:10]}"

    def copy_keys(self, files: tuple[str, ...], **changes: str):
        settings = {**self.settings, **changes}
        (self.project_dir / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in settings.items())
        )
        base = ("-p", self.project, "--profile", "omega", "--profile", "omega-ee")
        self.addCleanup(_compose, self.project_dir, files, *base, "down", "-v")
        return _compose(
            self.project_dir,
            files,
            *base,
            "run",
            "--rm",
            "--no-deps",
            "omega-keys-init",
        )

    def read_as(self, user: int, volume: str) -> dict[str, str]:
        """The files of a volume, read by the container's user, by name."""
        listing = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                f"{user}:{user}",
                "-v",
                f"{self.project}_{volume}:/keys:ro",
                "alpine:3.21",
                "sh",
                "-euc",
                "cd /keys; for f in *; do stat -c '%u %a' $f | tr '\\n' ' ';"
                " base64 $f | tr -d '\\n'; echo \" $f\"; done",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(listing.returncode, 0, listing.stderr)
        files = {}
        for line in listing.stdout.splitlines():
            owner, mode, content, name = line.split(" ")
            self.assertEqual((int(owner), mode), (user, "400"), name)
            files[name] = base64.b64decode(content).decode()
        return files

    def test_each_service_can_read_its_keys_and_no_others(self) -> None:
        private_key = Path(self.settings["OMEGA_ISSUER_PRIVATE_KEY_PATH"]).read_text()
        keyring = Path(self.settings["OMEGA_HOST_EVENTS_SECRETS_FILE"]).read_text()
        public_keys = json.loads(
            Path(self.settings["OMEGA_ASSERTION_JWKS_FILE"]).read_text()
        )
        for files, _, app_user in STACKS:
            with self.subTest(files=files):
                result = self.copy_keys(files)
                self.assertEqual(result.returncode, 0, result.stderr)

                app = self.read_as(app_user, "omega_app_keys")
                self.assertEqual(app["issuer.pem"], private_key)
                self.assertEqual(
                    app["host-events-secret"].strip(),
                    json.loads(keyring)["keys"][0]["secret"],
                )

                gateway = self.read_as(1000, "omega_gateway_keys")
                self.assertEqual(
                    set(gateway), {"jwks.json", "host-events-secrets.json"}
                )
                self.assertEqual(gateway["host-events-secrets.json"], keyring)

                server = self.read_as(1000, "omega_ee_keys")
                self.assertEqual(
                    set(server), {"host-assertions.json", "host-events-secrets.json"}
                )
                trust = json.loads(server["host-assertions.json"])
                self.assertEqual(trust["issuer"], "https://localhost/omega")
                self.assertEqual(trust["jwks"], public_keys)
                _compose(
                    self.project_dir,
                    files,
                    "-p",
                    self.project,
                    "--profile",
                    "omega",
                    "--profile",
                    "omega-ee",
                    "down",
                    "-v",
                )

    def test_a_wrong_setting_is_named_and_stops_the_start(self) -> None:
        folder = self.project_dir / "missing.json"
        folder.mkdir()  # what Docker makes of a host path that does not exist
        for setting, value in (
            ("OMEGA_ASSERTION_JWKS_FILE", str(folder)),
            ("OMEGA_HOST_EVENTS_SECRETS_FILE", str(folder)),
            ("OMEGA_ASSERTION_ISSUER", "http://localhost/omega"),
            ("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID", "another-key"),
        ):
            with self.subTest(setting=setting):
                result = self.copy_keys(STACKS[0][0], **{setting: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(setting, result.stdout + result.stderr)
                self.assertIn("deploy/README.md", result.stdout + result.stderr)


@unittest.skipUnless(_docker_ready(), "needs a running Docker")
class ImagePullTests(unittest.TestCase):
    """`docker compose pull` with Omega images built on this machine."""

    def test_an_image_that_is_only_on_this_machine_is_used_as_it_is(self) -> None:
        tag = f"omega-only-here-{uuid.uuid4().hex[:10]}:1"
        subprocess.run(
            ["docker", "import", "-", tag],
            input=bytes(10240),  # an empty tar archive
            capture_output=True,
            check=True,
        )
        self.addCleanup(
            subprocess.run,
            ["docker", "image", "rm", tag],
            capture_output=True,
            check=False,
        )
        services = ("omega-gateway", "omega-console-bundle", "omega-ee")
        settings = HOST_FILES | {
            "OMEGA_GATEWAY_IMAGE": tag,
            "OMEGA_CONSOLE_STATIC_IMAGE": tag,
            "OMEGA_EE_IMAGE": tag,
        }
        for files, _, _ in STACKS:
            with (
                self.subTest(files=files),
                tempfile.TemporaryDirectory(prefix="omega-pull-") as tmp,
            ):
                (Path(tmp) / ".env").write_text(
                    "".join(f"{key}={value}\n" for key, value in settings.items())
                )
                result = _compose(Path(tmp), files, "pull", *services)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
