"""How bin/install writes .env values (bin/lib/env.sh set_env_var and
bin/lib/secrets.sh write_secrets).

The shell libraries run under /bin/bash with PATH set to a directory of
recording shims only: every external program they start appends its argv to
a record file and then runs the real program. The tests read the written .env
back and check that no written value appears in any recorded argv, that the
file stays private (0600) and that other lines are kept byte for byte.
Nothing here starts Docker or needs a running stack."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Programs the libraries may start. Any other program is not on PATH, so a
# new external call fails the run instead of going unrecorded.
TOOLS = (
    "awk", "base64", "cat", "cmp", "cut", "grep", "head", "iconv", "mktemp",
    "mv", "openssl", "python3", "rm", "sed", "tail", "tr", "uname", "wc",
)

# Keys write_secrets fills on a fresh Standalone install.
GENERATED = (
    "SECRET_KEY", "PG_PASSWORD", "MINIO_ROOT_PASSWORD", "AGENTCC_INTERNAL_API_KEY",
    "AGENTCC_ADMIN_TOKEN", "CH_PASSWORD", "INTEGRATION_ENCRYPTION_KEY",
    "AGENTCC_WEBHOOK_SECRET", "REDIS_PASSWORD", "FI_COLLECTOR_MEDIA_SECRET",
    "FI_API_SECRET_PEPPER", "OMEGA_HUB_CHECKER_TOKEN", "CODE_EXECUTOR_API_TOKEN",
    "AGENTCC_MCP_STATE_KEYS",
    "PROPERTY_CATALOG_API_PASSWORD", "PROPERTY_CATALOG_CONSUMER_PASSWORD",
)

# Extra keys write_secrets fills on a fresh Distributed install.
DISTRIBUTED_GENERATED = (
    *GENERATED,
    "PEERDB_CATALOG_PASSWORD", "PEERDB_MINIO_ROOT_PASSWORD",
    "PEERDB_SERVER_PASSWORD", "PEERDB_UI_PASSWORD", "PEERDB_UI_NEXTAUTH_SECRET",
)

FRESH_ENV = (
    "# Kept as is.\n"
    "COMPOSE_PROJECT_NAME=env-test\n"
    "SECRET_KEY=CHANGEME-secret-key\n"
    "PG_PASSWORD=CHANGEME-pg-password\n"
    "MINIO_ROOT_PASSWORD=CHANGEME-minio-password\n"
    "S3_SECRET_KEY=CHANGEME-minio-password\n"
    "AGENTCC_INTERNAL_API_KEY=CHANGEME-internal-key\n"
    "AGENTCC_ADMIN_TOKEN=CHANGEME-admin-token\n"
    "CH_PASSWORD=\n"
    "INTEGRATION_ENCRYPTION_KEY=\n"
    "AGENTCC_WEBHOOK_SECRET=\n"
    "REDIS_PASSWORD=\n"
    "FI_COLLECTOR_MEDIA_SECRET=\n"
    "FI_API_SECRET_PEPPER=\n"
    "FI_API_SECRET_PEPPERS_RETIRED=\n"
    "OMEGA_HUB_CHECKER_TOKEN=\n"
    "CODE_EXECUTOR_API_TOKEN=\n"
    "AGENTCC_MCP_STATE_KEYS=\n"
    "PROPERTY_CATALOG_API_PASSWORD=oss-observed-reader-local-only\n"
    "PROPERTY_CATALOG_CONSUMER_PASSWORD=oss-observed-writer-local-only\n"
    "LITERAL_LINE=  spaced \\ value | & / $HOME #  \n"
)

# Obviously fake values with the characters a sed replacement would mangle.
SPECIAL_VALUES = (
    "fake|pipe&amp/slash\\back\\\\double",
    "fake-$HOME-${PATH}-#hash 'single' \"double\" ü",
    "fake\\1\\&|s|x|g",
)


def parse_env(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


class InstallEnvWriterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="install-env-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name) / "repo"
        self.work.mkdir()
        self.env_file = self.work / ".env"
        self.record = Path(temporary.name) / "calls.jsonl"
        self.record.touch()
        self.shims = Path(temporary.name) / "shims"
        self.shims.mkdir()
        for tool in TOOLS:
            real = shutil.which(tool)
            if real is None:
                continue
            shim = self.shims / tool
            shim.write_text(
                f"#!{sys.executable} -I\n"
                "import json, os, sys\n"
                "with open(os.environ['ENV_TEST_RECORD'], 'a') as log:\n"
                "    log.write(json.dumps(sys.argv) + '\\n')\n"
                f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n"
            )
            shim.chmod(0o700)

    def write_env(self, text: str, mode: int = 0o600):
        self.env_file.write_text(text)
        self.env_file.chmod(mode)

    def run_bash(self, script: str, *args: str, value: str = ""):
        return subprocess.run(
            ["/bin/bash", "-c", script, "-", str(self.work), str(ROOT), *args],
            env={"PATH": str(self.shims), "ENV_TEST_RECORD": str(self.record),
                 "ENV_TEST_VALUE": value, "LC_ALL": "C"},
            capture_output=True, timeout=120,
        )

    def set_env_var(self, name: str, value: str):
        return self.run_bash(
            'set -euo pipefail\ncd "$1"\nsource "$2/bin/lib/env.sh"\n'
            'set_env_var "$3" "$ENV_TEST_VALUE"\n',
            name, value=value,
        )

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def assert_not_in_any_argv(self, value: str, label: str):
        leaked = any(value in argument for call in self.calls() for argument in call)
        self.assertFalse(leaked, f"{label} was passed as a program argument")

    def assert_private_and_clean(self):
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [".env"])

    def test_fresh_install_secrets_never_reach_program_arguments(self):
        self.write_env(FRESH_ENV)
        result = self.run_bash(
            "set -Eeuo pipefail\n"
            'cd "$1"\n'
            'source "$2/bin/lib/env.sh"\n'
            'source "$2/bin/lib/secrets.sh"\n'
            "ok() { :; }\nwarn() { :; }\ndie() { printf '%s\\n' \"$*\" >&2; exit 4; }\n"
            "preflight_fail() { printf 'unexpected preflight_fail\\n' >&2; exit 1; }\n"
            "docker() {\n"
            '  if [[ "$1" == "volume" ]]; then\n'
            '    printf "Error response from daemon: get %s: no such volume\\n" "$3" >&2\n'
            "    return 1\n"
            "  fi\n"
            "  return 0\n"
            "}\n"
            "write_secrets 1 0 env-test\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        # The shims were used: the libraries' own grep calls are on record.
        self.assertTrue(any(Path(call[0]).name == "grep" for call in self.calls()))

        text = self.env_file.read_text()
        values = parse_env(text)
        for key in GENERATED:
            with self.subTest(key=key):
                value = values[key]
                self.assertTrue(len(value) >= 32, key)
                self.assertFalse(value.startswith("CHANGEME-"), key)
                self.assertNotIn(
                    value,
                    ("oss-observed-reader-local-only", "oss-observed-writer-local-only"),
                    key,
                )
                self.assert_not_in_any_argv(value, key)
        self.assertTrue(values["S3_SECRET_KEY"] == values["MINIO_ROOT_PASSWORD"])

        lines = text.splitlines(keepends=True)
        original = FRESH_ENV.splitlines(keepends=True)
        self.assertEqual(len(lines), len(original))
        self.assertEqual([line.split("=", 1)[0] for line in lines],
                         [line.split("=", 1)[0] for line in original])
        for kept in ("# Kept as is.\n", "COMPOSE_PROJECT_NAME=env-test\n",
                     "LITERAL_LINE=  spaced \\ value | & / $HOME #  \n"):
            self.assertTrue(kept in lines, kept)
        self.assert_private_and_clean()

    def test_fresh_distributed_install_generates_redis_catalog_and_peerdb_secrets(self):
        self.write_env(FRESH_ENV)
        result = self.run_bash(
            "set -Eeuo pipefail\n"
            'cd "$1"\n'
            'source "$2/bin/lib/env.sh"\n'
            'source "$2/bin/lib/secrets.sh"\n'
            "ok() { :; }\nwarn() { :; }\ndie() { printf '%s\\n' \"$*\" >&2; exit 4; }\n"
            "preflight_fail() { printf 'unexpected preflight_fail\\n' >&2; exit 1; }\n"
            "docker() {\n"
            '  if [[ "$1" == "volume" ]]; then\n'
            '    printf "Error response from daemon: get %s: no such volume\\n" "$3" >&2\n'
            "    return 1\n"
            "  fi\n"
            "  return 0\n"
            "}\n"
            "write_secrets 1 1 env-test\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        values = parse_env(self.env_file.read_text())
        for key in DISTRIBUTED_GENERATED:
            with self.subTest(key=key):
                value = values[key]
                self.assertTrue(len(value) >= 32, key)
                self.assertFalse(value.startswith("CHANGEME-"), key)
                self.assertNotIn(
                    value,
                    (
                        "postgres",
                        "_peerdb_minioadmin",
                        "peerdb",
                        "peerdb-local-dev",
                        "oss-observed-reader-local-only",
                        "oss-observed-writer-local-only",
                    ),
                    key,
                )
                self.assert_not_in_any_argv(value, key)
        self.assert_private_and_clean()

    def test_special_characters_replace_every_line_exactly(self):
        for index, value in enumerate(SPECIAL_VALUES):
            with self.subTest(case=index):
                self.write_env("A=1\nTOKEN=CHANGEME-one\nB=two\nTOKEN=CHANGEME-two\nC=3")
                self.record.write_text("")
                result = self.set_env_var("TOKEN", value)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertTrue(
                    self.env_file.read_text()
                    == f"A=1\nTOKEN={value}\nB=two\nTOKEN={value}\nC=3\n"
                )
                self.assert_not_in_any_argv(value, "the value")
                self.assert_private_and_clean()

    def test_special_characters_are_appended_exactly(self):
        for index, value in enumerate(SPECIAL_VALUES):
            with self.subTest(case=index):
                # The last line has no newline; the new line must not join it.
                self.write_env("A=1\nTOKENS=other")
                self.record.write_text("")
                result = self.set_env_var("TOKEN", value)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertTrue(self.env_file.read_text() == f"A=1\nTOKENS=other\nTOKEN={value}\n")
                self.assert_not_in_any_argv(value, "the value")
                self.assert_private_and_clean()

    def test_missing_env_file_is_created_private(self):
        result = self.set_env_var("TOKEN", "fake-value")
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(self.env_file.read_text(), "TOKEN=fake-value\n")
        self.assert_private_and_clean()

    def test_a_world_readable_env_file_ends_private(self):
        # Starts from 0644, so the check fails unless set_env_var itself makes the file private.
        self.write_env("A=1\nTOKEN=CHANGEME-one\n", mode=0o644)
        result = self.set_env_var("TOKEN", "fake-value")
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(self.env_file.read_text(), "A=1\nTOKEN=fake-value\n")
        self.assert_private_and_clean()

    def test_an_interrupted_write_leaves_no_temporary_file(self):
        # SIGTERM the helper while it writes; the trap must remove the temporary file.
        self.write_env("A=1\n")
        result = self.run_bash(
            'set -uo pipefail\ncd "$1"\nsource "$2/bin/lib/env.sh"\n'
            'printf() { if [[ "${1-}" == "%s" ]]; then python3 -c "import os, signal; os.kill(os.getppid(), signal.SIGTERM)"; fi; builtin printf "$@"; }\n'
            'set_env_var TOKEN "$ENV_TEST_VALUE"; echo "rc=$?"\n',
            value="fake-value",
        )
        self.assertIn(b"rc=", result.stdout + result.stderr)
        self.assertEqual(self.env_file.read_text(), "A=1\n")
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [".env"])

    def test_multiline_values_and_bad_names_are_refused_without_changes(self):
        before = "A=1\nTOKEN=kept\n"
        cases = (("TOKEN", "fake-first\nfake-second"), ("TOKEN", "fake-value\n"),
                 ("BAD-NAME", "fake-value"), ("", "fake-value"), ("A=B", "fake-value"))
        for index, (name, value) in enumerate(cases):
            with self.subTest(case=index):
                self.write_env(before)
                result = self.set_env_var(name, value)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.env_file.read_text(), before)
                self.assert_private_and_clean()


if __name__ == "__main__":
    unittest.main()
