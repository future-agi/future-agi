"""deploy/standalone/bin/start: the bundled object storage's root keys.

With the compose defaults (MINIO_ROOT_USER and MINIO_ROOT_PASSWORD unset, so
every key is "futureagi"), or with .env.example copied as it ships (its
CHANGEME- placeholder as the password), the store gets a random pair kept in
one file under /data, the same on every start, and the app gets it too. Keys an
operator set are used as they are. The function runs from the sourced script
against a temporary directory; `chown` is a stub that records its arguments,
since the tests do not run as root.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
START_SCRIPT = ROOT / "deploy" / "standalone" / "bin" / "start"
SETTINGS = ROOT / "futureagi" / "tfc" / "settings" / "settings.py"
SETTINGS_HOOK = SETTINGS.with_name("bundled_object_storage.py")
ENV_EXAMPLE = ROOT / ".env.example"

KEY_NAMES = (
    "ROOT_ACCESS_KEY_ID",
    "ROOT_SECRET_ACCESS_KEY",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "MINIO_ROOT_USER",
    "MINIO_ROOT_PASSWORD",
)

# What docker-compose.yml and the image give bin/start without ./bin/install's
# .env.
COMPOSE_DEFAULTS = {
    "STORAGE_BUNDLED_SERVER": "versitygw",
    "STORAGE_BACKEND": "minio",
    "STORAGE_BUNDLED": "true",
    "S3_ENDPOINT_URL": "http://127.0.0.1:9005",
    "MINIO_ROOT_USER": "futureagi",
    "MINIO_ROOT_PASSWORD": "futureagi",
    "S3_ACCESS_KEY": "futureagi",
    "S3_SECRET_KEY": "futureagi",
}


def env_example_password() -> str:
    """MINIO_ROOT_PASSWORD as .env.example ships it."""
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.startswith("MINIO_ROOT_PASSWORD="):
            return line.split("=", 1)[1]
    raise AssertionError(".env.example sets no MINIO_ROOT_PASSWORD")


PROBE = (
    'source "$1"; resolve_standalone_object_storage_credentials "$2" futureagi; '
    "for name in " + " ".join(KEY_NAMES) + "; do "
    'printf "%s=%s\\n" "$name" "${!name-}"; done'
)


class ObjectStorageCredentialsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="standalone-object-keys-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.keys_dir = self.tmp / "data" / "secrets"
        self.keys_file = self.keys_dir / "object-storage"
        self.stubs = self.tmp / "stubs"
        self.stubs.mkdir()
        self.chown_log = self.tmp / "chown.log"
        self.write_chown_stub(0)

    def write_chown_stub(self, status: int) -> None:
        stub = self.stubs / "chown"
        stub.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.chown_log}"\nexit {status}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    def start(self, **env: str) -> tuple[dict[str, str], str]:
        """Runs the function with env as the container's environment; returns
        the six key names as it left them, and its stderr."""
        run_env = {
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LC_ALL": "C",
            **env,
        }
        result = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                PROBE,
                "test",
                str(START_SCRIPT),
                str(self.keys_dir),
            ],
            env=run_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        values = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        self.assertEqual(set(values), set(KEY_NAMES))
        return values, result.stderr

    def file_keys(self) -> tuple[str, str]:
        lines = self.keys_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2, "the file holds the access and secret key")
        self.assertTrue(lines[0].startswith("access_key="))
        self.assertTrue(lines[1].startswith("secret_key="))
        return lines[0].split("=", 1)[1], lines[1].split("=", 1)[1]

    def mode(self, path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    def assert_store_and_app_use(self, values, access, secret):
        for name in ("ROOT_ACCESS_KEY_ID", "S3_ACCESS_KEY", "MINIO_ROOT_USER"):
            self.assertEqual(values[name], access, name)
        for name in ("ROOT_SECRET_ACCESS_KEY", "S3_SECRET_KEY", "MINIO_ROOT_PASSWORD"):
            self.assertEqual(values[name], secret, name)

    def test_defaults_get_a_generated_pair_in_a_file_only_futureagi_reads(self):
        values, stderr = self.start(**COMPOSE_DEFAULTS)

        self.assertTrue(self.keys_file.is_file())
        self.assertEqual(self.mode(self.keys_file), 0o640)
        self.assertEqual(self.mode(self.keys_dir), 0o750)
        chowns = self.chown_log.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"-h root:futureagi {self.keys_dir}", chowns)
        self.assertIn(f"-h root:futureagi {self.keys_file}", chowns)
        # Written whole: no temporary file is left next to it.
        names = sorted(path.name for path in self.keys_dir.iterdir())
        self.assertEqual(names, ["object-storage"])

        access, secret = self.file_keys()
        self.assertRegex(access, r"^[0-9A-F]{20}$")
        self.assertRegex(secret, r"^[0-9a-f]{40}$")
        self.assert_store_and_app_use(values, access, secret)

        # Says where the keys are, never what they are.
        self.assertIn(str(self.keys_file), stderr)
        self.assertNotIn(access, stderr)
        self.assertNotIn(secret, stderr)

    def test_a_second_start_reuses_the_same_pair(self):
        first, _ = self.start(**COMPOSE_DEFAULTS)
        content = self.keys_file.read_bytes()

        second, stderr = self.start(**COMPOSE_DEFAULTS)

        self.assertEqual(second, first)
        self.assertEqual(self.keys_file.read_bytes(), content)
        self.assertEqual(self.mode(self.keys_file), 0o640)
        self.assertEqual(stderr, "")

    def test_two_installs_get_different_pairs(self):
        first, _ = self.start(**COMPOSE_DEFAULTS)
        self.keys_file.unlink()

        second, _ = self.start(**COMPOSE_DEFAULTS)

        self.assertNotEqual(second["ROOT_ACCESS_KEY_ID"], first["ROOT_ACCESS_KEY_ID"])
        self.assertNotEqual(
            second["ROOT_SECRET_ACCESS_KEY"], first["ROOT_SECRET_ACCESS_KEY"]
        )

    def test_env_example_copied_as_it_ships_gets_a_generated_pair(self):
        # `cp .env.example .env && docker compose up -d`: compose passes the
        # placeholder as MINIO_ROOT_PASSWORD and S3_SECRET_KEY, and the user
        # stays the default.
        placeholder = env_example_password()
        self.assertTrue(placeholder.startswith("CHANGEME-"), placeholder)
        env = {
            **COMPOSE_DEFAULTS,
            "MINIO_ROOT_PASSWORD": placeholder,
            "S3_SECRET_KEY": placeholder,
        }

        values, stderr = self.start(**env)

        self.assertEqual(self.mode(self.keys_file), 0o640)
        access, secret = self.file_keys()
        self.assertRegex(access, r"^[0-9A-F]{20}$")
        self.assertRegex(secret, r"^[0-9a-f]{40}$")
        self.assert_store_and_app_use(values, access, secret)
        self.assertIn(str(self.keys_file), stderr)
        self.assertNotIn(secret, stderr)

        # The next start reads the same pair back.
        content = self.keys_file.read_bytes()
        again, stderr = self.start(**env)
        self.assertEqual(again, values)
        self.assertEqual(self.keys_file.read_bytes(), content)
        self.assertEqual(stderr, "")

    def test_placeholders_count_as_shipped_keys(self):
        cases = [
            {
                "MINIO_ROOT_USER": "CHANGEME-user",
                "S3_ACCESS_KEY": "CHANGEME-user",
                "MINIO_ROOT_PASSWORD": "CHANGEME-password",
                "S3_SECRET_KEY": "CHANGEME-password",
            },
            {"S3_ACCESS_KEY": "CHANGEME-user"},
            {"ROOT_SECRET_ACCESS_KEY": "CHANGEME-"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                values, _ = self.start(**{**COMPOSE_DEFAULTS, **overrides})

                access, secret = self.file_keys()
                self.assertEqual(values["ROOT_ACCESS_KEY_ID"], access)
                self.assertEqual(values["ROOT_SECRET_ACCESS_KEY"], secret)
                self.assertEqual(values["S3_SECRET_KEY"], secret)
                self.keys_file.unlink()

    def test_keys_an_operator_set_are_used_as_they_are(self):
        placeholder = env_example_password()
        cases = [
            # ./bin/install's .env: a generated password, the default user.
            {"MINIO_ROOT_PASSWORD": "generated", "S3_SECRET_KEY": "generated"},
            # An operator's user with the placeholder password.
            {
                "MINIO_ROOT_USER": "operator",
                "S3_ACCESS_KEY": "operator",
                "MINIO_ROOT_PASSWORD": placeholder,
                "S3_SECRET_KEY": placeholder,
            },
            # Only the exact, upper-case CHANGEME- prefix is a placeholder, as
            # in bin/lib/secrets.sh.
            {"MINIO_ROOT_PASSWORD": "CHANGEME", "S3_SECRET_KEY": "CHANGEME"},
            {"MINIO_ROOT_PASSWORD": "changeme-x", "S3_SECRET_KEY": "changeme-x"},
            {"MINIO_ROOT_USER": "operator", "S3_ACCESS_KEY": "operator"},
            {
                "MINIO_ROOT_USER": "operator",
                "MINIO_ROOT_PASSWORD": "operator-secret",
                "S3_ACCESS_KEY": "operator",
                "S3_SECRET_KEY": "operator-secret",
            },
            {"ROOT_ACCESS_KEY_ID": "operator", "ROOT_SECRET_ACCESS_KEY": "secret"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                env = {**COMPOSE_DEFAULTS, **overrides}
                values, stderr = self.start(**env)

                self.assertFalse(self.keys_dir.exists())
                self.assertFalse(self.chown_log.exists())
                self.assertEqual(stderr, "")
                for name in ("S3_ACCESS_KEY", "S3_SECRET_KEY"):
                    self.assertEqual(values[name], env[name], name)
                for name in ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"):
                    self.assertEqual(values[name], env[name], name)
                self.assertEqual(
                    values["ROOT_ACCESS_KEY_ID"],
                    env.get("ROOT_ACCESS_KEY_ID", env["S3_ACCESS_KEY"]),
                )
                self.assertEqual(
                    values["ROOT_SECRET_ACCESS_KEY"],
                    env.get("ROOT_SECRET_ACCESS_KEY", env["S3_SECRET_KEY"]),
                )

    def test_other_object_storage_servers_keep_the_compose_keys(self):
        env = {**COMPOSE_DEFAULTS, "STORAGE_BUNDLED_SERVER": ""}

        values, _ = self.start(**env)

        self.assertFalse(self.keys_dir.exists())
        for name in KEY_NAMES:
            self.assertEqual(values[name], "futureagi", name)

    def test_an_app_on_another_store_keeps_its_keys(self):
        # A compose override that points S3_* at another store: only the
        # bundled store's root keys change.
        for overrides in (
            {"S3_ENDPOINT_URL": "http://minio:9000"},
            {"STORAGE_BACKEND": "s3"},
            {"STORAGE_BUNDLED": "false"},
        ):
            with self.subTest(overrides=overrides):
                values, _ = self.start(**{**COMPOSE_DEFAULTS, **overrides})

                access, secret = self.file_keys()
                self.assertEqual(values["ROOT_ACCESS_KEY_ID"], access)
                self.assertEqual(values["ROOT_SECRET_ACCESS_KEY"], secret)
                for name in (
                    "S3_ACCESS_KEY",
                    "S3_SECRET_KEY",
                    "MINIO_ROOT_USER",
                    "MINIO_ROOT_PASSWORD",
                ):
                    self.assertEqual(values[name], "futureagi", name)

    def test_every_form_of_the_bundled_endpoint_counts(self):
        for endpoint in (
            "http://127.0.0.1:9005/",
            "HTTP://LOCALHOST:9005",
            "127.0.0.1:9007",
            "https://[::1]:9005",
        ):
            with self.subTest(endpoint=endpoint):
                values, _ = self.start(
                    **{**COMPOSE_DEFAULTS, "S3_ENDPOINT_URL": endpoint}
                )

                access, secret = self.file_keys()
                self.assert_store_and_app_use(values, access, secret)

    def test_a_file_without_a_valid_pair_is_replaced(self):
        for content in (
            "",
            "access_key=short\nsecret_key=short\n",
            "access_key=futureagi\nsecret_key=futureagi\n",
            "secret_key=" + "a" * 40 + "\n",
        ):
            with self.subTest(content=content):
                self.keys_dir.mkdir(parents=True, exist_ok=True)
                self.keys_file.write_text(content, encoding="utf-8")
                self.keys_file.chmod(0o644)

                values, _ = self.start(**COMPOSE_DEFAULTS)

                access, secret = self.file_keys()
                self.assertRegex(access, r"^[0-9A-F]{20}$")
                self.assertRegex(secret, r"^[0-9a-f]{40}$")
                self.assertEqual(self.mode(self.keys_file), 0o640)
                self.assert_store_and_app_use(values, access, secret)

    def test_a_valid_file_is_kept_and_its_mode_restored(self):
        access = "Q" * 20
        secret = "s" * 40
        self.keys_dir.mkdir(parents=True)
        self.keys_file.write_text(
            f"access_key={access}\nsecret_key={secret}", encoding="utf-8"
        )
        self.keys_file.chmod(0o644)

        values, _ = self.start(**COMPOSE_DEFAULTS)

        self.assertEqual(self.mode(self.keys_file), 0o640)
        self.assert_store_and_app_use(values, access, secret)

    def test_without_the_app_group_only_root_reads_the_file(self):
        self.write_chown_stub(1)

        values, _ = self.start(**COMPOSE_DEFAULTS)

        self.assertEqual(self.mode(self.keys_dir), 0o700)
        self.assertEqual(self.mode(self.keys_file), 0o600)
        access, secret = self.file_keys()
        self.assert_store_and_app_use(values, access, secret)

    def test_refuses_symlink_secrets_directory_without_modifying_target(self):
        target_dir = self.tmp / "victim-root"
        target_dir.mkdir(mode=0o700)
        target_dir.chmod(0o700)
        self.keys_dir.parent.mkdir(parents=True, exist_ok=True)
        self.keys_dir.symlink_to(target_dir)

        run_env = {
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LC_ALL": "C",
            **COMPOSE_DEFAULTS,
        }
        result = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                PROBE,
                "test",
                str(START_SCRIPT),
                str(self.keys_dir),
            ],
            env=run_env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertFalse(self.chown_log.exists())
        self.assertEqual(self.mode(target_dir), 0o700)
        self.assertFalse((target_dir / "object-storage").exists())

    def test_refuses_symlink_keys_file_without_modifying_target(self):
        target_file = self.tmp / "victim-file"
        target_file.write_text("original\n", encoding="utf-8")
        target_file.chmod(0o600)
        self.keys_dir.mkdir(parents=True, exist_ok=True)
        self.keys_file.symlink_to(target_file)

        run_env = {
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LC_ALL": "C",
            **COMPOSE_DEFAULTS,
        }
        result = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                PROBE,
                "test",
                str(START_SCRIPT),
                str(self.keys_dir),
            ],
            env=run_env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(target_file.read_text(encoding="utf-8"), "original\n")
        self.assertEqual(self.mode(target_file), 0o600)


class ObjectStorageCredentialsWiringTests(unittest.TestCase):
    def test_start_resolves_the_keys_before_supervisord_starts(self):
        script = START_SCRIPT.read_text(encoding="utf-8")
        main = script.split('if [ "${BASH_SOURCE[0]}" != "$0" ]; then', 1)[1]
        call = 'resolve_standalone_object_storage_credentials /data/secrets "$STANDALONE_GID"'
        self.assertIn(call, main)
        self.assertLess(
            main.index(call), main.index("\n        start_isolated_objects\n")
        )
        self.assertLess(main.index(call), main.index("exec supervisord"))
        # Nothing else in the script falls back to the default keys.
        self.assertEqual(script.count(":-futureagi}"), 2)

    def test_settings_read_the_file_start_writes(self):
        hook = SETTINGS_HOOK.read_text(encoding="utf-8")
        self.assertRegex(
            hook, r'(?m)^KEYS_FILE = Path\("/data/secrets/object-storage"\)$'
        )
        settings = SETTINGS.read_text(encoding="utf-8")
        self.assertRegex(settings, r"(?m)^apply_bundled_store_keys\(\)$")

    def test_start_and_settings_count_the_same_keys_as_shipped(self):
        hook = SETTINGS_HOOK.read_text(encoding="utf-8")
        self.assertRegex(hook, r'(?m)^DEFAULT_KEY = "futureagi"$')
        self.assertRegex(hook, r'(?m)^PLACEHOLDER_PREFIX = "CHANGEME-"$')
        script = START_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('[ "$1" = futureagi ] || [[ "$1" == CHANGEME-* ]]', script)


if __name__ == "__main__":
    unittest.main()
