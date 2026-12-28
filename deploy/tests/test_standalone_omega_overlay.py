"""The Omega server the self-host overlays start (deploy/docker-compose.omega.*.yml).

What each container is given is read from the configuration Compose renders for
a .env that names the key files, as a customer's does: the .env itself is an
env_file of the Omega containers, so every path in it reaches them too. The
omega-keys-init tests run that service for real and read the volumes it fills
back as the user of each container; they need Docker. The init-keys.sh tests
need openssl only. What omega-keys-init accepts and refuses is tested with the
script itself, services/omega-gateway/test/copy-keys.test.mjs."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
import unittest.mock
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INIT_KEYS = ROOT / "services/omega-gateway/scripts/init-keys.sh"
COPY_KEYS = "services/omega-gateway/scripts/copy-keys.mjs"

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
# What the overlays give Future AGI itself (deploy/omega-app-defaults.env).
APP_DEFAULTS = {
    "OMEGA_SQUAD_DELEGATION_ISSUER": "https://localhost/omega",
    "OMEGA_SQUAD_DELEGATION_KEY_ID": "selfhost-1",
    "OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE": "/etc/futureagi/omega-keys/issuer.pem",
    "OMEGA_HOST_EVENTS_URL": "http://host.docker.internal:8787/host/events",
    "OMEGA_HOST_EVENTS_ALLOW_HTTP": "1",
    "OMEGA_HOST_EVENTS_SECRET_FILE": "/etc/futureagi/omega-keys/host-events-secret",
}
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
    """Compose with a .env of its own; `files` are of this checkout or absolute."""
    for name in ("deploy", "services"):  # paths in the files start here
        if not (project_dir / name).exists():
            (project_dir / name).symlink_to(ROOT / name)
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


def _render(
    files: tuple[str, ...], settings: dict[str, str], override: dict | None = None
) -> dict:
    """The services Compose renders. `override` is the docker-compose.override.yml,
    between the stack and the overlay, where bin/install writes it."""
    with tempfile.TemporaryDirectory(prefix="omega-overlay-") as tmp:
        (Path(tmp) / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in settings.items())
        )
        if override is not None:
            own = Path(tmp) / "docker-compose.override.yml"
            own.write_text(json.dumps({"services": override}))  # JSON is YAML
            files = (files[0], str(own), *files[1:])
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
                    # The server the gateway uses, at a name this service knows.
                    self.assertEqual(
                        env["OMEGA_HOST_EVENTS_URL"],
                        services["omega-gateway"]["environment"]["OMEGA_REMOTE_BASE_URL"]
                        + "/host/events",
                    )
                    self.assertIn(
                        "host.docker.internal", " ".join(service["extra_hosts"])
                    )
                    for key in (
                        "OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE",
                        "OMEGA_HOST_EVENTS_SECRET_FILE",
                        "OMEGA_HOST_EVENTS_SECRETS_FILE",
                    ):
                        self.assertTrue(_is_mounted(service, env[key]), key)

    def test_your_own_signing_settings_win_wherever_you_set_them(self) -> None:
        own = {key: f"own-{number}" for number, key in enumerate(APP_DEFAULTS)}
        folder = tempfile.TemporaryDirectory(prefix="omega-own-")
        self.addCleanup(folder.cleanup)
        own_file = Path(folder.name) / "own.env"
        own_file.write_text("".join(f"{key}={value}\n" for key, value in own.items()))
        for files, app_services, _ in STACKS:
            for where, settings, override in (
                ("nowhere", {}, None),
                (".env", own, None),
                (
                    "docker-compose.override.yml",
                    {},
                    {name: {"environment": own} for name in app_services},
                ),
                (
                    "an env_file of docker-compose.override.yml",
                    {},
                    {name: {"env_file": [str(own_file)]} for name in app_services},
                ),
            ):
                services = _render(files, {**HOST_FILES, **settings}, override)
                wanted = APP_DEFAULTS if where == "nowhere" else own
                for name in app_services:
                    with self.subTest(files=files, service=name, set_in=where):
                        env = services[name]["environment"]
                        self.assertEqual({key: env.get(key) for key in wanted}, wanted)

    def test_the_job_that_reports_removed_people_is_registered_as_switched_on(
        self,
    ) -> None:
        # On Distributed another service registers it than the one that runs it,
        # and without these settings it registers an hourly clean-up instead.
        env = _render(STACKS[1][0], HOST_FILES)["postgres-schema-bootstrap"][
            "environment"
        ]
        for key in ("OMEGA_SQUAD_DELEGATION_ISSUER", "OMEGA_HOST_EVENTS_URL"):
            self.assertEqual(env.get(key), APP_DEFAULTS[key])

    def test_no_service_needs_the_key_copy_to_succeed(self) -> None:
        # One that did would make Compose leave the others unstarted as well.
        for files, app_services, _ in STACKS:
            waiting = {
                name: service["depends_on"]["omega-keys-init"]
                for name, service in _render(files, HOST_FILES).items()
                if "omega-keys-init" in (service.get("depends_on") or {})
            }
            self.assertEqual(
                set(waiting), {*app_services, "omega-gateway", "omega-ee"}, files
            )
            for name, condition in waiting.items():
                with self.subTest(files=files, service=name):
                    self.assertIs(condition["required"], False)
                    self.assertEqual(
                        condition["condition"], "service_completed_successfully"
                    )

    def test_the_installer_can_tell_that_telemetry_is_off(self) -> None:
        settings = {**HOST_FILES, "FUTURE_AGI_TELEMETRY_DISABLED": "true"}
        script = (
            'source "$1"; compose_state_render; compose_state_classify "$COMPOSE_RENDER"'
            '; echo "$COMPOSE_STATE $COMPOSE_STATE_CAUSE"'
        )
        for files, _, _ in STACKS:
            with (
                self.subTest(files=files),
                tempfile.TemporaryDirectory(prefix="omega-overlay-") as tmp,
            ):
                (Path(tmp) / ".env").write_text(
                    "".join(f"{key}={value}\n" for key, value in settings.items())
                )
                for name in ("deploy", "services"):
                    (Path(tmp) / name).symlink_to(ROOT / name)
                result = subprocess.run(
                    ["bash", "-c", script, "-", str(ROOT / "bin/lib/compose_state.sh")],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=120,
                    env={
                        **_clean_env(),
                        "DC": f"docker compose --project-directory {tmp}",
                        "COMPOSE_RENDERS": "1",
                        "COMPOSE_FILE": os.pathsep.join(
                            str(ROOT / name) for name in files
                        ),
                        "COMPOSE_PROFILES": ",".join(PROFILES),
                    },
                )
                self.assertEqual(result.stdout.strip(), "off", result.stderr)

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

    def test_a_key_name_of_your_own_comes_with_the_settings_that_name_it(self) -> None:
        result = self.run_script(str(self.folder), "prod-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        settings = dict(line.split("=", 1) for line in result.stdout.splitlines())
        self.assertEqual(settings["OMEGA_GATEWAY_HOST_EVENTS_KEY_ID"], "prod-1")
        self.assertEqual(settings["OMEGA_SQUAD_DELEGATION_KEY_ID"], "prod-1")

    def test_the_settings_name_the_keys_that_are_there(self) -> None:
        names = {"OMEGA_GATEWAY_HOST_EVENTS_KEY_ID", "OMEGA_SQUAD_DELEGATION_KEY_ID"}
        for made_as, asked in (("selfhost-1", "prod-1"), ("prod-1", None)):
            with self.subTest(made_as=made_as, asked=asked):
                folder = str(self.folder / made_as)
                self.assertEqual(self.run_script(folder, made_as).returncode, 0)
                result = self.run_script(folder, *([asked] if asked else []))
                self.assertEqual(result.returncode, 0, result.stderr)
                settings = dict(line.split("=", 1) for line in result.stdout.splitlines())
                printed = {settings[name] for name in names & set(settings)}
                self.assertEqual(printed, {made_as} - {"selfhost-1"})
                self.assertEqual("keep their name" in result.stderr, asked is not None)

    def test_only_names_are_shown(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        file = self.folder / "host-events-secrets.json"
        made = json.loads(file.read_text())["keys"][0]["secret"]
        typed = "Correct.horse_battery-staple.2026"
        name, uuid4 = "selfhost-1", str(uuid.uuid4())
        for key_id, secret, said in (
            # The two in each other's place.
            (made, name, "in each other's place"),
            (made, uuid4, "as long as a secret"),
            (typed, uuid4, "as long as a secret"),
            ("a-short-one", name, "in each other's place"),
        ):
            for indent, turned in ((None, False), (2, False), (2, True)):
                with self.subTest(said=said, indent=indent, turned=turned):
                    pair = [("keyId", key_id), ("secret", secret)]
                    entry = dict(pair[::-1] if turned else pair)
                    file.write_text(json.dumps({"keys": [entry]}, indent=indent))
                    result = self.run_script()
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(said, result.stderr)
                    for value in (key_id, secret):
                        if value != name:
                            self.assertNotIn(value, result.stdout + result.stderr)
        # A long name next to a secret that is one.
        for args in ((), (str(self.folder), uuid4)):
            file.write_text(json.dumps({"keys": [{"keyId": uuid4, "secret": made}]}))
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"OMEGA_GATEWAY_HOST_EVENTS_KEY_ID={uuid4}\n", result.stdout)
            self.assertNotIn(made, result.stdout + result.stderr)
        file.write_text(json.dumps({"keys": [{"keyId": made}]}))
        self.assertIn("as long as a secret", self.run_script().stderr)
        # Right ones with signs of their own in the secret, and a second key.
        for secret in (made, 'a "quoted" \\ secret, 32 signs or more', "with } in it " + made):
            with self.subTest(length=len(secret)):
                keys = [{"secret": secret, "keyId": "prod-1"}, {"keyId": "b", "secret": made}]
                file.write_text(json.dumps({"keys": keys}, indent=2))
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID=prod-1\n", result.stdout)
                self.assertNotIn(secret, result.stdout + result.stderr)

    def test_a_second_run_changes_nothing(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        before = {file.name: file.read_bytes() for file in self.folder.iterdir()}
        self.assertEqual(self.run_script().returncode, 0)
        after = {file.name: file.read_bytes() for file in self.folder.iterdir()}
        self.assertEqual(before, after)

    def test_runs_at_the_same_time_make_one_pair(self) -> None:
        # The shared secret is there already, so nothing but the lock keeps them apart.
        self.assertEqual(self.run_script().returncode, 0)
        for name in ("issuer.pem", "issuer.jwks.json"):
            (self.folder / name).unlink()
        runs = [
            subprocess.Popen(
                ["bash", str(INIT_KEYS), str(self.folder)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(4)
        ]
        printed = {run.communicate(timeout=120)[0] for run in runs}
        self.assertEqual([run.returncode for run in runs], [0] * 4)
        self.assertEqual(len(printed), 1)
        self.assertEqual(
            {file.name for file in self.folder.iterdir()},
            {"host-events-secrets.json", "issuer.pem", "issuer.jwks.json"},
        )
        # Made again from the private key, the public file is the same.
        public = self.folder / "issuer.jwks.json"
        before = public.read_bytes()
        public.unlink()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(public.read_bytes(), before)

    def test_a_lock_that_stays_is_named(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        lock = self.folder / ".lock"
        lock.touch()
        shims = self.folder.parent / "shims"
        shims.mkdir()
        (shims / "sleep").write_text("#!/bin/sh\n")  # a minute that takes no time
        # Ubuntu 26.04's can tell two callers at once that they made the folder.
        (shims / "mkdir").write_text(
            '#!/bin/sh\nfor last; do :; done\n/bin/mkdir "$@" 2>/dev/null || [ -e "$last" ]\n'
        )
        for shim in shims.iterdir():
            shim.chmod(0o700)
        path = f"{shims}{os.pathsep}{os.environ['PATH']}"
        with unittest.mock.patch.dict(os.environ, PATH=path):
            result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"remove {lock}", result.stderr)
        self.assertTrue(lock.is_file())

    def test_the_lock_of_a_killed_run_is_taken_over(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        lock = self.folder / ".lock"
        gone = subprocess.run(
            ["bash", "-c", "echo $$ $HOSTNAME"], capture_output=True, text=True
        )
        pid, host = gone.stdout.split()
        lock.write_text(gone.stdout)
        for name in ("issuer.pem", "issuer.jwks.json"):
            (self.folder / name).unlink()
        started = time.monotonic()
        runs = [
            subprocess.Popen(
                ["bash", str(INIT_KEYS), str(self.folder)], stdout=subprocess.DEVNULL
            )
            for _ in range(4)
        ]
        self.assertEqual([run.wait(timeout=120) for run in runs], [0] * 4)
        self.assertLess(time.monotonic() - started, 55)
        self.assertEqual(
            {file.name for file in self.folder.iterdir()},
            {"host-events-secrets.json", "issuer.pem", "issuer.jwks.json"},
        )
        shims = self.folder.parent / "shims"
        shims.mkdir()
        (shims / "sleep").write_text("#!/bin/sh\n")
        (shims / "sleep").chmod(0o700)
        path = f"{shims}{os.pathsep}{os.environ['PATH']}"
        # A run that goes on, and one on another machine that shares the folder.
        for holder in (f"{os.getpid()} {host}\n", f"{pid} not-{host}\n"):
            with self.subTest(holder=holder.split()[1] == host):
                lock.write_text(holder)
                with unittest.mock.patch.dict(os.environ, PATH=path):
                    result = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(lock.read_text(), holder)

    def test_a_run_whose_shell_alone_was_killed_spoils_nothing(self) -> None:
        shims = self.folder.parent / "shims"
        shims.mkdir()
        # As openssl does it: the file is opened first and written at the end,
        # here once the next run is through.
        slow = shims / "openssl"
        real = shutil.which("openssl")
        slow.write_text(
            f'#!/bin/sh\n[ "$1" = genpkey ] || exec {real} "$@"\n'
            'for out; do :; done; exec 3> "$out"; : > "$0.started"\n'
            'until [ -e "$0.go" ]; do sleep 0.1; done\n'
            f'{real} genpkey -algorithm RSA >&3 2>/dev/null; : > "$0.done"\n'
        )
        slow.chmod(0o700)
        path = f"{shims}{os.pathsep}{os.environ['PATH']}"
        first = subprocess.Popen(
            ["bash", str(INIT_KEYS), str(self.folder)],
            env={**os.environ, "PATH": path},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(Path(f"{slow}.go").touch)
        started = Path(f"{slow}.started")
        deadline = time.monotonic() + 60
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(started.exists())
        first.kill()
        first.wait()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        names = ("issuer.pem", "issuer.jwks.json")
        made = [(self.folder / name).read_bytes() for name in names]
        Path(f"{slow}.go").touch()
        while not Path(f"{slow}.done").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(Path(f"{slow}.done").exists())
        self.assertEqual([(self.folder / name).read_bytes() for name in names], made)
        self.assertEqual(
            {file.name for file in self.folder.iterdir()},
            {"host-events-secrets.json", *names},
        )
        # The public file, made again from the private key, is the same.
        (self.folder / "issuer.jwks.json").unlink()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual((self.folder / "issuer.jwks.json").read_bytes(), made[1])

    def test_a_file_an_interrupted_run_left_empty_is_made_again(self) -> None:
        self.assertEqual(self.run_script().returncode, 0)
        secrets = self.folder / "host-events-secrets.json"
        secrets.write_text("")
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(json.loads(secrets.read_text())["keys"][0]["keyId"], "selfhost-1")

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

    @classmethod
    def setUpClass(cls) -> None:
        cls.image = f"omega-keys-test-{uuid.uuid4().hex[:10]}:1"
        built = subprocess.run(
            ["docker", "build", "-t", cls.image, str(ROOT / "services/omega-gateway")],
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        if built.returncode != 0:
            raise AssertionError(built.stderr)
        cls.addClassCleanup(
            subprocess.run,
            ["docker", "image", "rm", "-f", cls.image],
            capture_output=True,
            check=False,
        )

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
        self.settings["OMEGA_GATEWAY_IMAGE"] = self.image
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
                "cd /keys; for f in $(ls); do stat -c '%u %a' $f | tr '\\n' ' ';"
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

    def test_a_wrong_setting_is_named_and_leaves_no_keys(self) -> None:
        folder = self.project_dir / "missing.json"
        folder.mkdir()  # what Docker makes of a host path that does not exist
        keyring = json.loads(
            Path(self.settings["OMEGA_HOST_EVENTS_SECRETS_FILE"]).read_text()
        )
        secret = keyring["keys"][0]["secret"]
        swapped = self.project_dir / "swapped.json"
        keyring["keys"] = [{"keyId": secret, "secret": "selfhost-1"}]
        swapped.write_text(json.dumps(keyring))
        for setting, value in (
            ("OMEGA_ASSERTION_JWKS_FILE", str(folder)),
            ("OMEGA_HOST_EVENTS_SECRETS_FILE", str(folder)),
            ("OMEGA_ISSUER_PRIVATE_KEY_PATH", str(folder)),
            ("OMEGA_ASSERTION_ISSUER", "http://localhost/omega"),
            ("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID", "another-key"),
            # Names and secrets in each other's place.
            ("OMEGA_HOST_EVENTS_SECRETS_FILE", str(swapped)),
            ("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID", secret),
            ("OMEGA_SQUAD_DELEGATION_KEY_ID", secret),
        ):
            with self.subTest(setting=setting):
                self.assertEqual(self.copy_keys(STACKS[0][0]).returncode, 0)
                result = self.copy_keys(STACKS[0][0], **{setting: value})
                self.assertNotEqual(result.returncode, 0)
                said = result.stdout + result.stderr
                self.assertRegex(said, rf"\b{setting}\b")
                self.assertIn("deploy/README.md", said)
                for name in (secret, secret[:16], "another-key"):
                    self.assertFalse(name in said, "a name or the secret is in the log")
                for user, volume in (
                    (10001, "omega_app_keys"),
                    (1000, "omega_gateway_keys"),
                    (1000, "omega_ee_keys"),
                ):
                    self.assertEqual(self.read_as(user, volume), {}, volume)

    def test_a_wrong_key_name_of_future_agi_alone_leaves_omega_on(self) -> None:
        for files, app_user in ((files, user) for files, _, user in STACKS):
            with self.subTest(files=files):
                self.assertEqual(self.copy_keys(files).returncode, 0)
                result = self.copy_keys(files, OMEGA_HOST_EVENTS_KEY_ID="another-key")
                said = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, said)
                self.assertRegex(said, r"\bOMEGA_HOST_EVENTS_KEY_ID\b")
                self.assertNotIn("another-key", said)
                self.assertNotIn(
                    "host-events-secret", self.read_as(app_user, "omega_app_keys")
                )
                self.assertIn("jwks.json", self.read_as(1000, "omega_gateway_keys"))
                base = ("-p", self.project, "--profile", "omega", "--profile", "omega-ee")
                _compose(self.project_dir, files, *base, "down", "-v")

    def test_future_agi_starts_when_the_copy_is_refused(self) -> None:
        keyring = Path(self.settings["OMEGA_HOST_EVENTS_SECRETS_FILE"]).read_text()
        secret = json.loads(keyring)["keys"][0]["secret"]
        # The rendered services with stand-ins for the big images. `slow` is the
        # databases: Future AGI is still waiting for them when the copy ends.
        for files, app_services, _ in STACKS:
            with self.subTest(files=files):
                settings = {**self.settings, "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID": secret}
                rendered = _render(files, settings)
                stand_in = {"image": self.image, "entrypoint": ["sleep", "300"]}
                slow = {
                    **stand_in,
                    "healthcheck": {
                        "test": ["CMD", "true"],
                        "interval": "4s",
                        "retries": 5,
                    },
                }
                services = {"slow": slow}
                for name in (*app_services, "omega-gateway", "omega-ee"):
                    wait = rendered[name]["depends_on"]["omega-keys-init"]
                    services[name] = {
                        **stand_in,
                        "depends_on": {
                            "omega-keys-init": wait,
                            "slow": {"condition": "service_healthy"},
                        },
                    }
                copy = rendered["omega-keys-init"]
                for volume in copy["volumes"]:  # not from the folder it was rendered in
                    if volume["target"] == "/copy-keys.mjs":
                        volume["source"] = str(ROOT / COPY_KEYS)
                services["omega-keys-init"] = {
                    key: copy[key]
                    for key in ("image", "entrypoint", "environment", "user", "volumes")
                }
                volumes = {
                    volume["source"]: {}
                    for volume in copy["volumes"]
                    if volume["type"] == "volume"
                }
                # One for each stack: the clean-up after a failure reads it again.
                stack = self.project_dir / f"{Path(files[0]).stem}.json"
                stack.write_text(
                    json.dumps({"services": services, "volumes": volumes})
                )
                project = ("-p", f"{self.project}-up")
                own = (str(stack),)
                self.addCleanup(
                    _compose, self.project_dir, own, *project, "down", "-v", "-t", "1"
                )
                up = _compose(self.project_dir, own, *project, "up", "-d")
                self.assertEqual(up.returncode, 0, up.stderr)
                running = _compose(
                    self.project_dir,
                    own,
                    *project,
                    "ps",
                    "--services",
                    "--status",
                    "running",
                ).stdout.split()
                self.assertLessEqual({"slow", *app_services}, set(running))
                log = _compose(
                    self.project_dir, own, *project, "logs", "omega-keys-init"
                ).stdout
                self.assertIn("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID", log)
                said = up.stdout + up.stderr + log
                self.assertFalse(secret[:16] in said, "the secret is in the output")
                _compose(self.project_dir, own, *project, "down", "-v", "-t", "1")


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
        services = (
            "omega-gateway",
            "omega-keys-init",
            "omega-console-bundle",
            "omega-ee",
        )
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
