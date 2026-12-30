"""Fake Docker/OpenSSL setup tests; one real daemon-free Compose dotenv roundtrip."""

import gzip
import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update.admin_tokens import DIRECTORY, admin_environment  # noqa: E402
from deploy.update.envfile import example_keys, read_env  # noqa: E402

CURRENT = "AGENTCC_ADMIN_TOKEN"
PREVIOUS = "AGENTCC_ADMIN_TOKEN_PREVIOUS"
MANUAL_COMPOSE_PREFIX = ("python3", "-I", "deploy/update/production_compose.py")
HELPER = ROOT / "deploy/update/production_compose.py"
# What the helper runs in place of Compose in the helper tests: it exits 7.
HELPER_CHILD = (sys.executable, "-c", "import sys; sys.exit(7)")
APPLICATION_SECRETS = (
    "SECRET_KEY", "FI_API_SECRET_PEPPER", "AGENTCC_INTERNAL_API_KEY", "AGENTCC_ADMIN_TOKEN",
    "AGENTCC_ADMIN_TOKEN_PREVIOUS", "AGENTCC_WEBHOOK_SECRET",
    "PG_PASSWORD", "REDIS_PASSWORD", "MINIO_ROOT_PASSWORD",
    "TRAJECTDB_API_KEY", "TRAJECTDB_OIDC_HS256_SECRET",
    "TRAJECTDB_ADMIN_API_KEY", "TRAJECTDB_READER_API_KEY",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY", "INTEGRATION_ENCRYPTION_KEY", "GATEWAY_POOL_MASTER_KEY", "EE_LICENSE_KEY",
    "RECAPTCHA_SECRET_KEY", "MAILGUN_API_KEY", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "FUTURE_AGI_CLOUD_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS", "CODE_EXECUTOR_API_TOKEN", "FI_COLLECTOR_ADMIN_TOKEN",
)


RETAINED_PEPPER_LINE = f'FI_API_SECRET_PEPPER="{"p" * 64}"\n'.encode()
# What a file from before TrajectDB lacks.
TRAJECTDB_KEYS = ("TRAJECTDB_API_KEY", "TRAJECTDB_OIDC_HS256_SECRET")
RETAINED_TRAJECTDB_LINES = (
    "".join(f'{key}="{"d" * 64}"\n' for key in TRAJECTDB_KEYS)
    + 'TRAJECTDB_TLS_DIR="/retained/trajectdb-tls"\n'
).encode()
# With the gateway's key and TrajectDB's settings, which setup fills in too when
# they are missing.
RETAINED_EXECUTOR_TOKEN_LINE = (
    f'CODE_EXECUTOR_API_TOKEN="{"t" * 64}"\nGATEWAY_POOL_MASTER_KEY="{"g" * 44}"\n'.encode()
    + RETAINED_TRAJECTDB_LINES
)
TLS_FILES = ("ca.crt", "tls.crt", "tls.key")
PUBLISHED_PEPPER = "local-dev-only-api-secret-pepper-replace-me"
PLACEHOLDER_PEPPER = "CHANGEME-api-secret-pepper"
OLDER_PEPPER = "an-older-operator-pepper-0123456789abcdef"


class ProductionSetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        deploy = self.root / "deploy"
        deploy.mkdir()
        for name in ("setup.sh", ".env.production.example"):
            shutil.copyfile(ROOT / "deploy" / name, deploy / name)
        shutil.copytree(
            ROOT / "deploy/update",
            deploy / "update",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        self.config = deploy / ".env.production"
        self.record = self.root / "calls.jsonl"
        executables = self.root / "fake-bin"
        executables.mkdir()
        fake = f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["SETUP_TEST_RECORD"], "a") as log:
    log.write(json.dumps([tool, *args]) + "\\n")
if tool == "openssl" and args[0] in ("req", "x509"):
    if args[0] == os.environ.get("SETUP_TEST_OPENSSL_FAILS"):
        sys.exit(1)
    real = os.environ["SETUP_TEST_REAL_OPENSSL"]
    os.execv(real, [real, *args])
elif tool == "openssl":
    assert args[:2] == ["rand", "-hex"]
    # A distinct value per call (call number in hex, padded), so a secret
    # wired to the wrong variable is caught.
    counter = Path(os.environ["SETUP_TEST_RECORD"] + ".openssl")
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    print(format(n, "x").rjust(2 * int(args[2]), "a"))
elif tool == "docker":
    assert args[0] == "compose"
    if args[1:] == ["version"]:
        sys.exit(0)
    assert "--env-file" in args
    assert (Path(os.environ["FI_ADMIN_ENV_DIR"]) / "backend.env").is_file()
    if os.environ.get("SETUP_TEST_FILE_CREDENTIALS_ONLY") and any(
        name in os.environ
        for name in ("TRAJECTDB_API_KEY", "TRAJECTDB_OIDC_HS256_SECRET", "TRAJECTDB_TLS_DIR")
    ):
        sys.exit(93)
    if any(name in os.environ for name in json.loads(os.environ.get("SETUP_TEST_ABSENT_ENV", "[]"))):
        sys.exit(94)
    if "config" in args:
        if os.environ.get("SETUP_TEST_INVALID_CONFIG"):
            sys.exit(17)
        if "--images" in args:
            print("futureagi/fi-collector:" + os.environ.get("FI_COLLECTOR_VERSION", "test-release"))
        elif "--format" in args and os.environ.get("SETUP_TEST_CONFIG_JSON"):
            print(os.environ["SETUP_TEST_CONFIG_JSON"])
    elif "pull" in args:
        pass
    elif "up" in args:
        sys.exit(int(os.environ.get("SETUP_TEST_UP_EXIT", "0")))
    else:
        sys.exit(91)
else:
    sys.exit(92)
'''
        for name in ("docker", "openssl"):
            path = executables / name
            path.write_text(fake)
            path.chmod(0o700)
        # A certificate of the operator's own, so only the tests about the
        # generated one run the real openssl.
        self.tls = self.root / "operator tls"
        self.tls.mkdir()
        for name in TLS_FILES:
            (self.tls / name).write_text(f"operator {name}\n")
        self.env = {
            "SETUP_TEST_REAL_OPENSSL": shutil.which("openssl"),
            "PATH": str(executables) + os.pathsep + os.defpath,
            "SETUP_TEST_RECORD": str(self.record),
            "FRONTEND_URL": "https://app.example.invalid",
            "BASE_URL": "https://app.example.invalid/api",
            "VITE_HOST_API": "/api",
            "FI_COLLECTOR_VERSION": "test-release",
            "FUTURE_AGI_VERSION": "test-backend-release",
            "FRONTEND_VERSION": "test-frontend-release",
            "AGENTCC_GATEWAY_VERSION": "test-gateway-release",
            "SERVING_VERSION": "test-serving-release",
            "CODE_EXECUTOR_VERSION": "test-executor-release",
            "SIMULATION_RUNNER_VERSION": "test-simulation-release",
            "TRAJECTDB_API_KEY": "private-key-$literal # ' \\ ü",
            "TRAJECTDB_OIDC_HS256_SECRET": "private-signing-$literal # ' \\ ø",
            "TRAJECTDB_TLS_DIR": str(self.tls),
        }

    def run_setup(self, *args, stdin="", **changes):
        env = {**self.env, **changes}
        result = subprocess.run(
            ["/bin/bash", str(self.root / "deploy/setup.sh"), *args],
            cwd=self.root, env=env, input=stdin, text=True,
            capture_output=True, timeout=30,
        )
        for key in APPLICATION_SECRETS:
            if env.get(key):
                self.assertTrue(env[key] not in result.stdout + result.stderr)
        return result

    def calls(self):
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def write_config(self, text=b"# supplied retained configuration\n"):
        """An installed file as setup leaves one: owner-only, with the admin token."""
        content = text + f"{CURRENT}=retained-fixture\n".encode()
        self.config.write_bytes(content)
        self.config.chmod(0o600)
        return content

    def run_helper(self, env_text, *, mode=0o600):
        """The production Compose helper on env_text, running HELPER_CHILD."""
        if self.config.exists():
            self.config.chmod(0o600)
        self.config.write_text(env_text)
        self.config.chmod(mode)
        return subprocess.run(
            [sys.executable, "-I", str(HELPER), *HELPER_CHILD,
             "--env-file", str(self.config)],
            cwd=self.root, env={"PATH": os.defpath}, text=True,
            capture_output=True, timeout=10,
        )

    def assert_no_lifecycle(self):
        self.assertFalse(any("pull" in call or "up" in call for call in self.calls()))

    def test_fresh_configuration_stores_supplied_trajectdb_settings_and_image(self):
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0)
        content = self.config.read_text()
        self.assert_compose_credentials(
            {key: self.env[key] for key in (*TRAJECTDB_KEYS, "TRAJECTDB_TLS_DIR")}
        )
        # The operator's certificate is used as it is.
        for name in TLS_FILES:
            self.assertEqual((self.tls / name).read_text(), f"operator {name}\n")
        self.assertIn("BASE_URL=https://app.example.invalid/api\n", content)
        self.assertIn("FI_COLLECTOR_VERSION=test-release\n", content)
        self.assertIn("FUTURE_AGI_VERSION=test-backend-release\n", content)
        self.assertIn("FRONTEND_VERSION=test-frontend-release\n", content)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assert_no_lifecycle()

    def test_noninteractive_missing_required_inputs_fail_without_hanging(self):
        for key in ("FRONTEND_URL", "BASE_URL", "VITE_HOST_API", "FI_COLLECTOR_VERSION",
                    "FUTURE_AGI_VERSION", "FRONTEND_VERSION", "AGENTCC_GATEWAY_VERSION",
                    "SERVING_VERSION", "CODE_EXECUTOR_VERSION", "SIMULATION_RUNNER_VERSION"):
            with self.subTest(key=key):
                result = self.run_setup("--non-interactive", "--skip-up", **{key: ""})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(key, result.stderr)
                self.assertFalse(self.config.exists())
        self.assert_no_lifecycle()

    def without_trajectdb(self):
        for key in (*TRAJECTDB_KEYS, "TRAJECTDB_TLS_DIR"):
            del self.env[key]

    def assert_generated_certificate(self, directory):
        """What the production overlay mounts, as TrajectDB and its clients read it."""
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            {path.name for path in directory.iterdir()}, {*TLS_FILES, ".gitignore"}
        )
        self.assertEqual((directory / ".gitignore").read_text(), "*\n")
        # Its directory keeps other users out; uid 10001 reads the mounted file.
        self.assertEqual((directory / "tls.key").stat().st_mode & 0o777, 0o644)

        def openssl(*args):
            return subprocess.run(
                [self.env["SETUP_TEST_REAL_OPENSSL"], *args],
                capture_output=True, text=True, timeout=20, check=True,
            ).stdout

        ca, certificate = directory / "ca.crt", directory / "tls.crt"
        self.assertIn(": OK", openssl("verify", "-CAfile", str(ca), str(certificate)))
        text = openssl("x509", "-in", str(certificate), "-noout", "-text")
        self.assertIn("DNS:trajectdb,", text)
        # Python 3.13 refuses a certificate without the first of these.
        for extension in (
            "X509v3 Authority Key Identifier", "X509v3 Subject Key Identifier",
            "CA:FALSE", "TLS Web Server Authentication",
        ):
            self.assertIn(extension, text)
        self.assertEqual(
            openssl("x509", "-in", str(certificate), "-noout", "-pubkey"),
            openssl("pkey", "-in", str(directory / "tls.key"), "-pubout"),
        )

    def test_fresh_configuration_generates_trajectdb_keys_and_certificate(self):
        self.without_trajectdb()
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = read_env(self.config)
        directory = self.root.resolve() / "deploy/trajectdb-tls"
        self.assertEqual(Path(installed["TRAJECTDB_TLS_DIR"]).resolve(), directory)
        self.assert_generated_certificate(directory)
        keys = [installed[key] for key in TRAJECTDB_KEYS]
        self.assertEqual(len(set(keys)), 2)
        for key in keys:
            self.assertRegex(key, r"^[0-9a-f]{64}$")
            self.assertNotIn(key, result.stdout + result.stderr)
        # One key by default: a separate one may not delete traces.
        self.assertEqual(installed["TRAJECTDB_ADMIN_API_KEY"], "")
        server = self.render_production_stack()["trajectdb"]
        self.assertTrue(
            server["environment"]["TRAJECTDB_API_KEYS"] == f"admin:{keys[0]}"
        )
        # Setup run again keeps the file and the certificate.
        before = {path: path.read_bytes() for path in (self.config, *directory.iterdir())}
        again = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_a_retained_file_gets_only_the_missing_trajectdb_settings(self):
        self.without_trajectdb()
        retained = RETAINED_EXECUTOR_TOKEN_LINE.removesuffix(RETAINED_TRAJECTDB_LINES)
        original = self.write_config(b"# retained\n" + RETAINED_PEPPER_LINE + retained)
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.config.read_bytes()
        self.assertTrue(after.startswith(original))
        added = after.removeprefix(original).decode().splitlines()
        self.assertEqual(
            [line.split("=", 1)[0] for line in added],
            [*TRAJECTDB_KEYS, "TRAJECTDB_TLS_DIR"],
        )
        self.assert_generated_certificate(self.root / "deploy/trajectdb-tls")

    def test_a_certificate_that_cannot_be_made_stops_setup(self):
        self.without_trajectdb()
        directory = self.root / "deploy/trajectdb-tls"
        for command in ("req", "x509"):
            with self.subTest(openssl=command):
                result = self.run_setup(
                    "--non-interactive", "--skip-up", SETUP_TEST_OPENSSL_FAILS=command
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Could not make the TrajectDB certificate", result.stderr)
                self.assertFalse(self.config.exists())
                # No half-made set, and no private key, is left behind.
                self.assertEqual([p.name for p in directory.iterdir()], [".gitignore"])
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_generated_certificate(directory)

    def test_a_partial_certificate_directory_is_refused_unchanged(self):
        (self.tls / "tls.key").unlink()
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("some but not all of ca.crt, tls.crt and tls.key", result.stderr)
        self.assertEqual({p.name for p in self.tls.iterdir()}, {"ca.crt", "tls.crt"})
        self.assertFalse(self.config.exists())

    def test_fresh_configuration_shares_one_generated_webhook_secret(self):
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0)
        lines = [line for line in self.config.read_text().splitlines()
                 if line.startswith("AGENTCC_WEBHOOK_SECRET=")]
        self.assertEqual(len(lines), 1)
        # The fake openssl prints a distinct value per call.
        self.assertTrue(lines[0].startswith('AGENTCC_WEBHOOK_SECRET="') and lines[0].endswith('"'))
        generated = lines[0].split("=", 1)[1].strip('"')
        self.assertEqual(len(generated), 64)
        # No other generated value in the file equals it.
        others = [line.split("=", 1)[1].strip('"') for line in self.config.read_text().splitlines()
                  if "=" in line and not line.startswith(("#", "AGENTCC_WEBHOOK_SECRET="))]
        self.assertNotIn(generated, others)
        # The real production stack, rendered with the generated file: the
        # gateway sends with, and the backend checks, that same value.
        services = self.render_production_stack()
        for name in ("backend", "agentcc-gateway"):
            with self.subTest(service=name):
                value = services[name]["environment"].get("AGENTCC_WEBHOOK_SECRET")
                self.assertTrue(value == generated, name)
        self.assert_no_lifecycle()

    def test_manual_production_commands_select_the_file_token(self):
        guarded = (
            f"{' '.join(MANUAL_COMPOSE_PREFIX)} docker compose "
            "--env-file deploy/.env.production -f docker-compose.distributed.yml "
            "-f deploy/docker-compose.production.yml"
        )
        for filename in (
            "README.md",
            "docker-compose.production.yml",
            ".env.production.example",
            "backup-postgres.sh",
        ):
            with self.subTest(filename=filename):
                text = (ROOT / "deploy" / filename).read_text()
                joined = text.replace("\\\n# ", "").replace("\\\n", "")
                examples = " ".join(joined.split())
                count = examples.count("docker compose ")
                # The Omega gateway examples run the Standalone and Distributed
                # setups' own files, without the production overlay.
                count -= sum(
                    examples.count(
                        f"docker compose -f {base} -f deploy/docker-compose.omega.{setup}.yml "
                    )
                    for base, setup in (
                        ("docker-compose.yml", "standalone"),
                        ("docker-compose.distributed.yml", "distributed"),
                    )
                )
                self.assertGreater(count, 0)
                self.assertEqual(examples.count(guarded), count)
                if filename == "README.md":
                    self.assertIn(
                        f"{guarded} -f docker-compose.native-tls.yml up -d", examples
                    )
                    self.assertIn(
                        "0 2 * * * cd /opt/futureagi && "
                        "/bin/bash deploy/backup-postgres.sh /backups",
                        text,
                    )
                elif filename == "backup-postgres.sh":
                    self.assertIn(
                        f"{guarded} exec -T postgres pg_dump -U futureagi futureagi",
                        examples,
                    )

    def test_nightly_backup_publishes_only_a_complete_dump(self):
        backups = self.root / "backups"
        backups.mkdir()
        docker = self.root / "fake-bin/docker"
        docker.write_text("#!/bin/sh\necho 'fixture dump'\n")

        def backup():
            return subprocess.run(
                ["/bin/bash", str(ROOT / "deploy/backup-postgres.sh"), str(backups)],
                cwd=self.root,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=5,
            )

        def assert_launcher_refusal():
            result = backup()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cannot read deploy/.env.production", result.stderr)

        assert_launcher_refusal()
        self.assertEqual(list(backups.iterdir()), [])

        self.config.write_text(f"{CURRENT}=installed-fixture\n")
        self.config.chmod(0o600)
        self.assertEqual(backup().returncode, 0)
        [archive] = backups.iterdir()
        self.assertRegex(archive.name, r"^pg-\d{4}-\d{2}-\d{2}\.sql\.gz$")
        saved = archive.read_bytes()
        self.assertEqual(gzip.decompress(saved), b"fixture dump\n")

        self.config.unlink()
        assert_launcher_refusal()
        self.assertEqual(list(backups.iterdir()), [archive])
        self.assertEqual(archive.read_bytes(), saved)

    def test_overlay_start_command_matches_manual_upgrade(self):
        deploy = ROOT / "deploy"
        readme = (deploy / "README.md").read_text()
        upgrade = readme.split("### Upgrading a production install\n", 1)[1]
        block = upgrade.split("```bash\n", 1)[1].split("```", 1)[0]
        lines = block.replace("\\\n", "").splitlines()
        [definition] = [line for line in lines if line.startswith('COMPOSE="')]
        [start] = [line for line in lines if line.startswith("$COMPOSE up ")]
        compose = definition.removeprefix('COMPOSE="').removesuffix('"')
        upgrade_command = compose.split() + start.split()[1:]

        overlay = (deploy / "docker-compose.production.yml").read_text()
        examples = overlay.replace("\\\n# ", "").splitlines()
        commands = [
            line.removeprefix("# ").split()
            for line in examples
            if line.startswith("# ")
        ]
        self.assertIn(upgrade_command, commands)

    def test_fresh_install_leaves_the_overlap_token_empty(self):
        result = self.run_setup(
            "--non-interactive",
            "--skip-up",
            SETUP_TEST_ABSENT_ENV=json.dumps([PREVIOUS]),
            **{PREVIOUS: "other-install-fixture"},
        )
        self.assertEqual(result.returncode, 0)
        installed = self.config.read_text()
        self.assertTrue("other-install-fixture" not in installed)
        self.assertNotIn("FI_ADMIN_ENV_DIR=", installed)
        self.assert_token_render(previous="")

    def assert_token_render(self, *, previous, current=None, previous_entry=None, **kw):
        if current is None:
            current = read_env(self.config)[CURRENT]
        [current_entry] = [
            line
            for line in self.config.read_text().splitlines()
            if line.startswith(f"{CURRENT}=")
        ]
        self.assertTrue(
            current_entry in (f"{CURRENT}={current}", f'{CURRENT}="{current}"')
        )
        overlap = previous if previous_entry is None else previous_entry
        shared = f"{current_entry}\n{PREVIOUS}={overlap}\n"
        sync = "AGENTCC_CONTROL_PLANE_TOKEN"
        (self.root / "backend.env").write_text(shared)
        (self.root / "gateway.env").write_text(
            shared + current_entry.replace(CURRENT, sync, 1) + "\n"
        )
        services = self.render_production_stack(check_projection=True, **kw)
        directory = Path((self.root / "projection-dir").read_text())
        receivers = (("backend", "backend.env"), ("agentcc-gateway", "gateway.env"))
        for name, filename in receivers:
            service = services[name]
            expected = {CURRENT: current, PREVIOUS: previous}
            if name == "agentcc-gateway":
                expected[sync] = current
            env = service["environment"]
            if "env_file" in service:
                # The last service env file takes precedence over the optional .env.
                entry = service["env_file"][-1]
                path = entry["path"] if isinstance(entry, dict) else entry
                self.assertEqual(Path(path), directory / filename)
                self.assertTrue(expected.keys().isdisjoint(env), name)
            else:
                for key, value in expected.items():
                    self.assertTrue(env.get(key) == value, (name, key))
        return services

    def test_rotation_reads_both_admin_tokens_from_the_installed_file(self):
        old = "original-fixture"
        current = "rotated-current-fixture"
        result = self.run_setup("--non-interactive", "--skip-up", **{CURRENT: old})
        self.assertEqual(result.returncode, 0)
        lines = self.config.read_text().splitlines(keepends=True)
        base = "".join(
            line
            for line in lines
            if not line.startswith((f"{CURRENT}=", f"{PREVIOUS}="))
        )
        exports = {CURRENT: old, PREVIOUS: "other-install-fixture"}
        for value in (old, "", None):
            with self.subTest(present=value is not None, empty=value == ""):
                entry = "" if value is None else f"{PREVIOUS}={value}\n"
                self.config.write_text(f"{base}{CURRENT}={current}\n{entry}")
                result = self.run_setup(
                    "--non-interactive",
                    "--skip-up",
                    SETUP_TEST_ABSENT_ENV=json.dumps(list(exports)),
                    **exports,
                )
                self.assertEqual(result.returncode, 0)
                self.assert_token_render(
                    current=current, previous=value or "", **exports
                )

    def test_token_values_do_not_expand_shell_references(self):
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0)
        with self.config.open("a") as stream:
            stream.write(f"{PREVIOUS}=${{OTHER_TOKEN}}\n")
        result = self.run_setup(
            "--non-interactive", "--skip-up", OTHER_TOKEN="other-install-fixture"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_lifecycle()

    def test_quoted_token_dollars_are_literal_during_render(self):
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0)
        base = self.config.read_text()
        for token in (r'"\$OTHER_TOKEN"', '"$$OTHER_TOKEN"'):
            with self.subTest(token=token):
                self.config.write_text(f"{base}{PREVIOUS}={token}\n")
                # Compose doubles literal dollars in reusable config output.
                self.assert_token_render(
                    previous="$$OTHER_TOKEN",
                    previous_entry=token,
                    OTHER_TOKEN="exported-fixture",
                )
        self.config.write_text(base + PREVIOUS + r'="\$${OTHER_TOKEN}"' + "\n")
        self.render_production_stack(
            expected_error=f"set {PREVIOUS} to a literal",
            OTHER_TOKEN="exported-fixture",
        )

    def test_host_status_help_selects_both_file_tokens(self):
        current = "installed-fixture"
        result = self.run_setup("--non-interactive", "--skip-up", **{CURRENT: current})
        self.assertEqual(result.returncode, 0)
        result = subprocess.run(
            ["/bin/bash", str(ROOT / "bin/install"), "--host-status-help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        [line] = [
            line
            for line in result.stdout.splitlines()
            if "--env-file" in line and "config --quiet" in line
        ]
        words = shlex.split(line)
        self.assertEqual(
            words[-4:],
            [
                "-f",
                "deploy/docker-compose.host-status.distributed.yml",
                "config",
                "--quiet",
            ],
        )
        self.assert_token_render(
            current=current,
            previous="",
            command=words[:-2],
            FI_HOST_UPDATE_STATUS_DIR=str(self.root / "slot"),
            FI_HOST_UPDATE_STATUS_SLOT="1" * 32,
            **{CURRENT: "retired-fixture", PREVIOUS: "other-install-fixture"},
        )

    def test_receivers_take_only_the_projected_credentials(self):
        current = "installed-current-fixture"
        previous = "installed-overlap-fixture"
        result = self.run_setup("--non-interactive", "--skip-up", **{CURRENT: current})
        self.assertEqual(result.returncode, 0)
        with self.config.open("a") as stream:
            stream.write(f"{PREVIOUS}={previous}\n")

        # Render with conflicting exports even while the projection is available.
        # The service env files, not Compose project interpolation, supply the keys.
        with admin_environment(self.config, {}) as env:
            directory = Path(env[DIRECTORY])
            services = self.assert_token_render(
                current=current,
                previous=previous,
                prefix=(),
                **{
                    **env,
                    CURRENT: "retired-fixture",
                    PREVIOUS: "other-install-fixture",
                    "FI_ADMIN_TOKENS_FROM_FILE": "1",
                },
            )
            if "env_file" not in services["backend"]:
                self.assertTrue(str(directory) not in json.dumps(services))
                (directory / "backend.env").unlink()
                self.render_production_stack(
                    prefix=(), expected_error="backend.env", **env
                )
        self.assertFalse(directory.exists())

    def test_base_updater_command_requires_the_target_release_helper(self):
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0)
        for exports in (
            {},
            {
                CURRENT: "retired-fixture",
                PREVIOUS: "other-install-fixture",
                "FI_ADMIN_TOKENS_FROM_FILE": "1",
            },
        ):
            with self.subTest(inherited=bool(exports)):
                self.render_production_stack(
                    prefix=(), expected_error="use the target release updater", **exports
                )

    def render_production_stack(
        self,
        *,
        command=None,
        prefix=MANUAL_COMPOSE_PREFIX,
        expected_error=None,
        check_projection=False,
        **exports,
    ):
        # Resolve outside the fake PATH. Only parse config: never a daemon call.
        try:
            from .compose_test_tools import compose_command
        except ImportError:
            from compose_test_tools import compose_command

        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
        if command is None:
            command = [
                *prefix, "docker", "compose", "--env-file", "deploy/.env.production",
                "-f", "docker-compose.distributed.yml",
                "-f", "deploy/docker-compose.production.yml",
            ]
        docker = command.index("docker")
        self.assertEqual(command[docker + 1], "compose")
        command[docker : docker + 2] = compose_command()
        command[command.index("deploy/.env.production")] = str(self.config)
        if check_projection:
            # Compare inside the launcher, before it removes the service env files.
            command[docker:docker] = [
                "/bin/sh",
                "-ec",
                "for file in backend.env gateway.env; do\n"
                '  cmp -s "$1/$file" "$FI_ADMIN_ENV_DIR/$file" || exit 1\n'
                "done\n"
                'printf %s "$FI_ADMIN_ENV_DIR" > "$1/projection-dir"\n'
                'shift; exec "$@"',
                "check-projection",
                str(self.root),
            ]
        rendered = subprocess.run(
            [*command, "config", "--format", "json"],
            cwd=ROOT,
            env={**env, **exports},
            text=True,
            capture_output=True,
            timeout=60,
        )
        if expected_error:
            self.assertNotEqual(rendered.returncode, 0)
            self.assertIn(expected_error, rendered.stderr)
            return None
        self.assertEqual(rendered.returncode, 0)  # Never print the rendered secrets.
        return json.loads(rendered.stdout)["services"]

    def assert_compose_credentials(self, expected):
        fixture = self.root / "literal.yml"
        fixture.write_text(
            "services:\n  probe:\n    image: unused:never-started\n    environment:\n"
            + "".join(f"      {key}: ${{{key}:?missing}}\n" for key in expected)
        )
        # Resolve outside the fake PATH. Only parse config: never a daemon call.
        try:
            from .compose_test_tools import compose_command
        except ImportError:
            from compose_test_tools import compose_command
        rendered = subprocess.run(
            [*compose_command(), "--env-file", str(self.config), "-f", str(fixture),
             "config", "--format", "json"],
            env={k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
            text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(rendered.returncode, 0)  # Never print the rendered secrets.
        values = json.loads(rendered.stdout)["services"]["probe"]["environment"]
        for key, value in expected.items():
            # Compose escapes $ for reusable config output, not for the process env.
            self.assertTrue(values[key] == value.replace("$", "$$"), key)

    def test_dotenv_backslash_boundaries_roundtrip(self):
        for index, value in enumerate(("trailing\\", "before\\'quote", "double\\\\", "double\\\\'quote")):
            with self.subTest(case=index):
                expected = dict.fromkeys(TRAJECTDB_KEYS, value)
                result = self.run_setup("--non-interactive", "--skip-up", **expected)
                self.assertEqual(result.returncode, 0)
                try:
                    self.assert_compose_credentials(expected)
                finally:
                    self.config.unlink()  # Own temporary fixture, not installed configuration.

    def test_all_retained_secrets_are_file_authoritative(self):
        expected = {key: "retained-" + key for key in APPLICATION_SECRETS}
        expected["TRAJECTDB_TLS_DIR"] = "/retained/trajectdb-tls"
        original = "".join(f"{key}={value}\n" for key, value in expected.items()).encode()
        self.config.write_bytes(original)
        self.config.chmod(0o600)
        conflicts = {key: f"private-conflicting-{key}" for key in APPLICATION_SECRETS}
        result = self.run_setup("--non-interactive", "--skip-up",
                                SETUP_TEST_ABSENT_ENV=json.dumps(list(APPLICATION_SECRETS)), **conflicts)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(self.config.read_bytes() == original)
        self.assert_compose_credentials(expected)
        self.assertFalse(any(call[0] == "openssl" for call in self.calls()))
        self.assert_no_lifecycle()

    def test_explicit_new_application_and_provider_secrets_are_preserved(self):
        expected = {
            key: "supplied-" + key + "-$ # \\\"'\\"
            for key in APPLICATION_SECRETS
            if key != "AGENTCC_ADMIN_TOKEN_PREVIOUS"
        }
        result = self.run_setup("--non-interactive", "--skip-up", **expected)
        self.assertEqual(result.returncode, 0)
        self.assert_compose_credentials(expected)
        self.assertFalse(any(call[0] == "openssl" for call in self.calls()))

    def test_provider_key_prompts_do_not_echo_in_a_terminal(self):
        self.assert_provider_terminal()

    def test_provider_prompt_restores_terminal_on_eof(self):
        self.assert_provider_terminal(eof=True)

    def assert_provider_terminal(self, *, eof=False):
        master, slave = os.openpty()
        original_terminal = termios.tcgetattr(slave)
        process = subprocess.Popen(
            ["/bin/bash", str(self.root / "deploy/setup.sh"), "--skip-up"],
            cwd=self.root, env=self.env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        secrets = {key: "private-tty-" + key for key in (
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}
        replies = {label.encode(): b"" for label in (
            "Backend tag", "Frontend tag", "Gateway tag", "Serving tag", "Code-executor tag")}
        replies.update({key.encode(): value.encode() for key, value in secrets.items()})
        transcript = b""
        pending = b""
        answered = set()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    transcript += chunk
                    pending += chunk
                    if pending.endswith(b": "):
                        for label, reply in replies.items():
                            if label not in answered and label in pending:
                                if label.decode() in secrets:
                                    self.assertFalse(termios.tcgetattr(master)[3] & termios.ECHO,
                                                     "secret prompt published before echo was disabled")
                                os.write(master, b"\x04" if eof and label.decode() in secrets else reply + b"\n")
                                answered.add(label)
                                pending = b""
                                break
                elif process.poll() is not None:
                    break
            status = process.wait(timeout=1)
            self.assertTrue(termios.tcgetattr(master) == original_terminal,
                            "terminal settings were not restored")
            if eof:
                self.assertNotEqual(status, 0)
                self.assertFalse(self.config.exists())
                self.assert_no_lifecycle()
                return
            self.assertEqual(status, 0)
            for key, value in secrets.items():
                self.assertIn(key.encode(), answered)
                self.assertTrue(value.encode() not in transcript, key)
            self.assert_compose_credentials(secrets)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(master)

    def test_interactive_eof_fails_instead_of_reprompting_forever(self):
        result = self.run_setup("--skip-up", FRONTEND_URL="")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.config.exists())
        self.assert_no_lifecycle()

    def test_existing_configuration_is_never_overwritten_or_secrets_regenerated(self):
        original = self.write_config(
            b"# operator-owned retained credentials\n" + RETAINED_PEPPER_LINE + RETAINED_EXECUTOR_TOKEN_LINE
        )
        result = self.run_setup("--skip-up", stdin="yes\n")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(self.config.read_bytes() == original)
        self.assertFalse(any(call[0] == "openssl" for call in self.calls()))
        self.assert_no_lifecycle()

    def test_fresh_configuration_keeps_ui_and_gateway_on_loopback(self):
        result = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = read_env(self.config)
        self.assertEqual(installed["FI_UI_BIND"], "127.0.0.1")
        self.assertEqual(installed["FI_GATEWAY_BIND"], "127.0.0.1")
        self.assertNotIn("FI_UI_BIND", result.stdout)
        services = self.render_production_stack()
        for name in ("frontend", "agentcc-gateway"):
            with self.subTest(service=name):
                binds = [
                    port.get("host_ip")
                    for port in services[name]["ports"]
                    if port.get("target") == 8080
                ]
                self.assertEqual(binds, ["127.0.0.1"])
        # Setup run again on the file it wrote: nothing to say.
        again = self.run_setup("--non-interactive", "--skip-up")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("FI_UI_BIND", again.stdout)
        self.assertNotIn("FI_GATEWAY_BIND", again.stdout)

    def test_existing_configuration_without_binds_gets_a_notice_and_no_write(self):
        retained = b"# retained\n" + RETAINED_PEPPER_LINE + RETAINED_EXECUTOR_TOKEN_LINE
        cases = (
            ("neither", b"", {}, ("FI_UI_BIND", "FI_GATEWAY_BIND")),
            ("commented", b"# FI_UI_BIND=\n#FI_GATEWAY_BIND=0.0.0.0\n", {},
             ("FI_UI_BIND", "FI_GATEWAY_BIND")),
            # Empty is every interface (bin/update writes it to keep such a
            # bind), so the notice about 127.0.0.1 would be wrong.
            ("empty", b"FI_UI_BIND=\nFI_GATEWAY_BIND=''\n", {}, ()),
            ("ui empty", b"FI_UI_BIND=\n", {}, ("FI_GATEWAY_BIND",)),
            ("ui exported empty", b"", {"FI_UI_BIND": ""}, ("FI_GATEWAY_BIND",)),
            ("ui set", b"FI_UI_BIND=0.0.0.0\n", {}, ("FI_GATEWAY_BIND",)),
            ("ui exported", b"", {"FI_UI_BIND": "0.0.0.0"}, ("FI_GATEWAY_BIND",)),
            ("both set", b"FI_UI_BIND=0.0.0.0\nFI_GATEWAY_BIND=127.0.0.1\n", {}, ()),
        )
        for label, binds, exported, named in cases:
            with self.subTest(case=label):
                original = self.write_config(retained + binds)
                result = self.run_setup("--non-interactive", "--skip-up", **exported)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.config.read_bytes() == original)
                notices = [line for line in result.stdout.splitlines()
                           if "on 127.0.0.1 only" in line]
                if not named:
                    self.assertEqual(notices, [])
                    continue
                [notice] = notices
                self.assertIn(f"does not set {' and '.join(named)}, so", notice)
                ports = {"FI_UI_BIND": "the UI (3000)",
                         "FI_GATEWAY_BIND": "the LLM gateway (8090)"}
                published = " and ".join(ports[name] for name in named)
                self.assertIn(f"publishes {published} on 127.0.0.1 only", notice)
                fix = " and ".join(f"{name}=0.0.0.0" for name in named)
                self.assertIn(f"set {fix} in {self.config}", notice)
                self.assertIn("Upgrading a production install", notice)
                for name in {"FI_UI_BIND", "FI_GATEWAY_BIND"} - set(named):
                    self.assertNotIn(name, notice)
        self.assertFalse(any(call[0] == "openssl" for call in self.calls()))
        self.assert_no_lifecycle()

    def test_existing_configuration_without_binds_still_starts(self):
        self.write_config(
            b"# retained\n" + RETAINED_PEPPER_LINE + RETAINED_EXECUTOR_TOKEN_LINE
        )
        result = self.run_setup("--non-interactive", "--confirm-initialized")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("on 127.0.0.1 only", result.stdout)
        self.assertEqual(len([c for c in self.calls() if "up" in c]), 1)

    def test_bind_upgrade_is_documented_where_production_upgrades_happen(self):
        template = ROOT / "deploy/.env.production.example"
        for name in ("FI_UI_BIND", "FI_GATEWAY_BIND"):
            with self.subTest(name=name):
                # Commented out: unset keeps the secure default, and plan.py
                # does not report it as a key a retained file lacks.
                self.assertIn(f"# {name}=127.0.0.1\n", template.read_text())
                self.assertNotIn(name, example_keys(template))
        readme = (ROOT / "deploy/README.md").read_text()
        upgrade = readme.split("### Upgrading a production install\n", 1)[1]
        upgrade = upgrade.split("\n### ", 1)[0]
        installation = (ROOT / "INSTALLATION.md").read_text()
        upgrading = installation.split("\n## Upgrading\n", 1)[1].split("\n## ", 1)[0]
        for text in (upgrade, upgrading):
            self.assertIn("FI_UI_BIND=0.0.0.0", text)
            self.assertIn("FI_GATEWAY_BIND=0.0.0.0", text)
            self.assertIn("deploy/setup.sh", text)
            self.assertIn("DOCKER-USER", text)

    def test_existing_configuration_open_to_other_users_is_refused_before_compose(self):
        original = self.write_config(b"# operator-owned retained credentials\n")
        for mode in (0o640, 0o604, 0o620):
            with self.subTest(mode=oct(mode)):
                self.config.chmod(mode)
                result = self.run_setup("--non-interactive", "--skip-up")
                self.assertEqual(result.returncode, 1)
                self.assertIn("is open to other users", result.stderr)
                self.assertIn("chmod 600", result.stderr)
                self.assertEqual(self.config.stat().st_mode & 0o777, mode)
                self.assertTrue(self.config.read_bytes() == original)
        self.assertFalse(any("config" in call for call in self.calls()))
        self.assert_no_lifecycle()

    def test_existing_configuration_without_the_admin_token_is_refused(self):
        for entry in ("", f"{CURRENT}=\n", f'{CURRENT}=""\n', f"{CURRENT}=''\n"):
            with self.subTest(entry=entry):
                self.config.write_text(
                    "# operator-owned retained credentials\n" + entry
                )
                self.config.chmod(0o600)
                result = self.run_setup("--non-interactive", "--skip-up")
                self.assertEqual(result.returncode, 1)
                self.assertIn("Invalid production configuration", result.stderr)
        # The helper stops before Compose runs.
        self.assertFalse(any("config" in call for call in self.calls()))
        self.assert_no_lifecycle()

    def test_helper_requires_the_current_admin_token(self):
        for entry in ("", f"{CURRENT}=\n", f'{CURRENT}=""\n', f"{CURRENT}=''\n"):
            with self.subTest(entry=entry):
                result = self.run_helper(
                    f"SECRET_KEY=other-fixture\n{PREVIOUS}=retiring-fixture\n{entry}"
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"set {CURRENT} in {self.config}", result.stderr)
                output = result.stdout + result.stderr
                for value in ("other-fixture", "retiring-fixture"):
                    self.assertTrue(value not in output, value)

    def test_helper_accepts_the_current_token_with_or_without_the_previous_one(self):
        for previous in (None, "", "''", '""', "retiring-fixture"):
            with self.subTest(previous=previous):
                entry = "" if previous is None else f"{PREVIOUS}={previous}\n"
                result = self.run_helper(f"{CURRENT}=current-fixture\n{entry}")
                self.assertEqual(result.returncode, 7)
                output = result.stdout + result.stderr
                for value in ("current-fixture", "retiring-fixture"):
                    self.assertTrue(value not in output, value)

    def test_helper_refuses_an_env_file_other_users_can_open(self):
        env_text = f"{CURRENT}=current-fixture\n"
        for mode in (0o644, 0o640, 0o604, 0o620, 0o602, 0o610, 0o601):
            with self.subTest(mode=oct(mode)):
                result = self.run_helper(env_text, mode=mode)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{self.config} is open to other users", result.stderr)
                self.assertIn(f"(mode {mode:04o})", result.stderr)
                self.assertIn(f"chmod 600 {self.config}", result.stderr)
                self.assertTrue("current-fixture" not in result.stdout + result.stderr)
        for mode in (0o600, 0o400):
            with self.subTest(mode=oct(mode)):
                self.assertEqual(self.run_helper(env_text, mode=mode).returncode, 7)

    def test_invalid_retained_config_is_not_silently_repaired(self):
        original = self.write_config(
            b"# missing required credentials\n" + RETAINED_PEPPER_LINE + RETAINED_EXECUTOR_TOKEN_LINE
        )
        result = self.run_setup("--non-interactive", "--skip-up", SETUP_TEST_INVALID_CONFIG="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.config.read_bytes() == original)
        self.assertFalse(any(call[0] == "openssl" for call in self.calls()))
        self.assert_no_lifecycle()

    def test_retained_trajectdb_settings_cannot_be_overridden_by_ambient_environment(self):
        original = self.write_config(
            b"# installed TrajectDB settings must come from this file\n"
            + RETAINED_PEPPER_LINE
            + RETAINED_EXECUTOR_TOKEN_LINE
        )
        result = self.run_setup("--non-interactive", "--skip-up", SETUP_TEST_FILE_CREDENTIALS_ONLY="1")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(self.config.read_bytes() == original)
        self.assert_no_lifecycle()

    def test_boot_requires_explicit_initialization_confirmation(self):
        self.write_config()
        result = self.run_setup("--non-interactive")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--confirm-initialized", result.stderr)
        self.assert_no_lifecycle()

    def test_confirmed_boot_validates_then_pulls_and_waits_without_building(self):
        self.write_config()
        result = self.run_setup("--non-interactive", "--confirm-initialized")
        self.assertEqual(result.returncode, 0)
        calls = self.calls()
        quiet = next(i for i, c in enumerate(calls) if "--quiet" in c)
        images = next(i for i, c in enumerate(calls) if "--images" in c)
        pull = next(i for i, c in enumerate(calls) if "pull" in c)
        self.assertLess(quiet, pull)
        self.assertLess(images, pull)
        up = [c for c in calls if "up" in c]
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0][up[0].index("up"):],
                         ["up", "-d", "--no-build", "--wait", "--wait-timeout", "1200"])
        self.assertFalse(any("--apply" in c or "--remove-orphans" in c for c in calls))
        commands = [
            shlex.split(line)
            for line in result.stdout.splitlines()
            if line.lstrip().startswith("cd ")
        ]
        compose_args = up[0][: up[0].index("up")]
        prefix = ["cd", str(self.root), "&&", *MANUAL_COMPOSE_PREFIX, *compose_args]
        self.assertEqual(
            commands,
            [
                [*prefix, "ps"],
                [*prefix, "exec", "backend", "python", "manage.py", "create_user"],
            ],
        )

    @unittest.skipUnless(sys.platform.startswith("linux"), "AppArmor is Linux-only")
    def test_unloaded_executor_apparmor_profile_stops_before_pull(self):
        # Only ./bin/install loads the profile; Docker would not start code-executor without it.
        (self.root / "bin/lib").mkdir(parents=True)
        shutil.copyfile(ROOT / "bin/lib/sandbox-host.sh", self.root / "bin/lib/sandbox-host.sh")
        policy = self.root / "apparmor-policy"

        def load(name, index):
            entry = policy / f"{name}.{index}"
            entry.mkdir(parents=True)
            (entry / "name").write_text(name + "\n")

        load("docker-default", 1)
        config = json.dumps({"services": {"code-executor": {
            "security_opt": ["no-new-privileges:true", "apparmor:fa-code-executor"]}}})
        self.write_config()
        result = self.run_setup("--non-interactive", "--confirm-initialized",
                                SETUP_TEST_CONFIG_JSON=config, SANDBOX_APPARMOR_POLICY=str(policy))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AppArmor profile fa-code-executor, which this host has not loaded", result.stderr)
        self.assertIn(f"cd {shlex.quote(str(self.root))} && sudo bash bin/lib/sandbox-profile.sh --no-recreate",
                      result.stderr)
        self.assert_no_lifecycle()

        load("fa-code-executor", 2)
        result = self.run_setup("--non-interactive", "--confirm-initialized",
                                SETUP_TEST_CONFIG_JSON=config, SANDBOX_APPARMOR_POLICY=str(policy))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len([c for c in self.calls() if "up" in c]), 1)

    def test_local_or_latest_collector_image_is_rejected_before_pull(self):
        self.write_config()
        for tag in ("local", "latest"):
            with self.subTest(tag=tag):
                result = self.run_setup("--non-interactive", "--confirm-initialized", FI_COLLECTOR_VERSION=tag)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_lifecycle()

    def test_failed_boot_is_not_retried_or_reported_successful(self):
        self.write_config()
        result = self.run_setup("--non-interactive", "--confirm-initialized", SETUP_TEST_UP_EXIT="19")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len([c for c in self.calls() if "up" in c]), 1)
        self.assertNotIn("Stack is up", result.stdout)


    def test_existing_config_with_weak_pepper_rotates_and_retires_previous(self):
        cases = (
            ("missing", b"SECRET_KEY=retained\n", PUBLISHED_PEPPER),
            ("empty", b"SECRET_KEY=retained\nFI_API_SECRET_PEPPER=\n", PUBLISHED_PEPPER),
            (
                "published",
                f"SECRET_KEY=retained\nFI_API_SECRET_PEPPER={PUBLISHED_PEPPER}\n".encode(),
                PUBLISHED_PEPPER,
            ),
            (
                "placeholder",
                f"SECRET_KEY=retained\nFI_API_SECRET_PEPPER={PLACEHOLDER_PEPPER}\n".encode(),
                PLACEHOLDER_PEPPER,
            ),
            (
                "existing_retired_preserved",
                (
                    f"SECRET_KEY=retained\nFI_API_SECRET_PEPPER={PUBLISHED_PEPPER}\n"
                    f"FI_API_SECRET_PEPPERS_RETIRED={OLDER_PEPPER}\n"
                ).encode(),
                f"{OLDER_PEPPER},{PUBLISHED_PEPPER}",
            ),
            (
                "existing_retired_deduped",
                (
                    f"SECRET_KEY=retained\nFI_API_SECRET_PEPPER={PUBLISHED_PEPPER}\n"
                    f"FI_API_SECRET_PEPPERS_RETIRED={OLDER_PEPPER},{PUBLISHED_PEPPER}\n"
                ).encode(),
                f"{OLDER_PEPPER},{PUBLISHED_PEPPER}",
            ),
        )
        for index, (label, original, expected_retired) in enumerate(cases, start=1):
            with self.subTest(case=label):
                # Owner-only, with the admin token the Compose helper requires.
                self.write_config(original + RETAINED_EXECUTOR_TOKEN_LINE)
                result = self.run_setup("--non-interactive", "--skip-up")
                self.assertEqual(result.returncode, 0, result.stderr)
                expected_pepper = format(index, "x").rjust(64, "a")
                self.assert_compose_credentials(
                    {
                        "SECRET_KEY": "retained",
                        "FI_API_SECRET_PEPPER": expected_pepper,
                        "FI_API_SECRET_PEPPERS_RETIRED": expected_retired,
                    }
                )
                # Re-running after rotation is a no-op (bytes unchanged).
                after = self.config.read_bytes()
                again = self.run_setup("--non-interactive", "--skip-up")
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertEqual(self.config.read_bytes(), after)

    def test_fresh_setup_replaces_weak_or_short_ambient_pepper_and_is_idempotent(self):
        import re

        cases = (
            ("published", PUBLISHED_PEPPER),
            ("placeholder", PLACEHOLDER_PEPPER),
            ("short", "too-short-pepper"),
            ("31_chars", "x" * 31),
        )
        for label, ambient in cases:
            with self.subTest(case=label):
                if self.config.exists():
                    self.config.unlink()
                result = self.run_setup(
                    "--non-interactive", "--skip-up", FI_API_SECRET_PEPPER=ambient
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.config.read_text(encoding="utf-8")
                match = re.search(
                    r'^FI_API_SECRET_PEPPER=["\x27]?([0-9a-f]{64})["\x27]?$',
                    text,
                    re.MULTILINE,
                )
                self.assertIsNotNone(
                    match, "64-hex FI_API_SECRET_PEPPER was not generated"
                )
                assert match is not None
                generated = match.group(1)
                self.assertNotEqual(generated, ambient)
                self.assertGreaterEqual(len(generated), 32)
                self.assertNotIn(generated, result.stdout + result.stderr)
                self.assert_compose_credentials({"FI_API_SECRET_PEPPER": generated})
                # Re-running setup keeps the generated pepper byte-identical.
                after = self.config.read_bytes()
                again = self.run_setup(
                    "--non-interactive", "--skip-up", FI_API_SECRET_PEPPER=ambient
                )
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertEqual(self.config.read_bytes(), after)

    def test_existing_config_rotation_ignores_short_ambient_pepper(self):
        self.write_config(b"SECRET_KEY=retained\n" + RETAINED_EXECUTOR_TOKEN_LINE)
        result = self.run_setup(
            "--non-interactive", "--skip-up", FI_API_SECRET_PEPPER="short-ambient"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected_pepper = format(1, "x").rjust(64, "a")
        self.assert_compose_credentials(
            {
                "SECRET_KEY": "retained",
                "FI_API_SECRET_PEPPER": expected_pepper,
                "FI_API_SECRET_PEPPERS_RETIRED": PUBLISHED_PEPPER,
            }
        )


if __name__ == "__main__":
    unittest.main()
