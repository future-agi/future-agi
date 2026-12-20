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
import os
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
    "awk", "base64", "cat", "cmp", "cut", "grep", "head", "iconv", "mktemp", "mv", "openssl",
    "python3", "rm", "sed", "tail", "tr", "uname", "wc",
)

# Keys write_secrets fills on a fresh Standalone install.
GENERATED = (
    "SECRET_KEY", "PG_PASSWORD", "MINIO_ROOT_PASSWORD", "AGENTCC_INTERNAL_API_KEY",
    "AGENTCC_ADMIN_TOKEN", "CH_PASSWORD", "INTEGRATION_ENCRYPTION_KEY",
    "AGENTCC_WEBHOOK_SECRET", "CODE_EXECUTOR_API_TOKEN", "FI_COLLECTOR_ADMIN_TOKEN",
    "REDIS_PASSWORD",
    "SQL_WORKBENCH_CH_PASSWORD",
    "FI_API_SECRET_PEPPER",
    "AGENTCC_MCP_STATE_KEYS",
    "FI_COLLECTOR_MEDIA_SECRET",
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
    "CODE_EXECUTOR_API_TOKEN=\n"
    "FI_COLLECTOR_ADMIN_TOKEN=\n"
    "REDIS_PASSWORD=\n"
    "SQL_WORKBENCH_CH_USER=\n"
    "SQL_WORKBENCH_CH_PASSWORD=\n"
    "FI_API_SECRET_PEPPER=\n"
    "FI_API_SECRET_PEPPERS_RETIRED=\n"
    "AGENTCC_MCP_STATE_KEYS=\n"
    "FI_COLLECTOR_MEDIA_SECRET=\n"
    "LITERAL_LINE=  spaced \\ value | & / $HOME #  \n"
)

# Obviously fake values with the characters a sed replacement would mangle,
# each with what set_env_var writes after `TOKEN=` so that env_value and
# Compose read the value back: in single quotes when that keeps it literal,
# else in double quotes with \ " $ escaped.
SPECIAL_VALUES = (
    ("fake|pipe&amp/slash\\back\\\\double", "'fake|pipe&amp/slash\\back\\\\double'"),
    (
        "fake-$HOME-${PATH}-#hash 'single' \"double\" ü",
        "\"fake-\\$HOME-\\${PATH}-#hash 'single' \\\"double\\\" ü\"",
    ),
    ("fake\\1\\&|s|x|g", "'fake\\1\\&|s|x|g'"),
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

    def env_value(self, name: str) -> bytes:
        """NAME's value as env_value reads it back from .env, byte for byte."""
        result = self.run_bash(
            'set -euo pipefail\ncd "$1"\nsource "$2/bin/lib/env.sh"\nenv_value "$3"\n',
            name,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout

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
            "ok() { :; }\nwarn() { :; }\n"
            "preflight_fail() { printf 'unexpected preflight_fail\\n' >&2; exit 1; }\n"
            "write_secrets 1 0 env-test\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        # The shims were used: set_env_var's mktemp calls are on record.
        self.assertTrue(any(Path(call[0]).name == "mktemp" for call in self.calls()))

        text = self.env_file.read_text()
        values = parse_env(text)
        for key in GENERATED:
            with self.subTest(key=key):
                value = values[key]
                self.assertTrue(len(value) >= 32, key)
                self.assertFalse(value.startswith("CHANGEME-"), key)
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

    def test_media_secret_is_replaced_only_when_the_collector_would_refuse_it(self):
        usable = "operator-media-secret-0123456789abcdef"
        cases = (
            ("FI_COLLECTOR_MEDIA_SECRET=\n", True),
            ("", True),
            ("FI_COLLECTOR_MEDIA_SECRET=CHANGEME-media\n", True),
            ("FI_COLLECTOR_MEDIA_SECRET=local-dev-only-collector-media-secret-replace-me\n", True),
            ("FI_COLLECTOR_MEDIA_SECRET=short-operator-value\n", True),
            (f"FI_COLLECTOR_MEDIA_SECRET={usable}\n", False),
        )
        for text, replaced in cases:
            with self.subTest(text=text):
                self.write_env("COMPOSE_PROJECT_NAME=env-test\n" + text)
                result = self.run_bash(
                    'set -uo pipefail\ncd "$1"\n'
                    'source "$2/bin/lib/env.sh"\nsource "$2/bin/lib/secrets.sh"\n'
                    "media_secret_needs_value\n"
                )
                self.assertEqual(result.returncode == 0, replaced, result.stderr.decode(errors="replace"))
        self.assertEqual(self.env_value("FI_COLLECTOR_MEDIA_SECRET"), usable.encode())

    def test_mcp_state_keys_trim_unicode_spaces_like_the_gateway(self):
        # The gateway trims each entry with Go's strings.TrimSpace before its 32-byte check;
        # a key that is only long enough with its surrounding no-break spaces is refused.
        cases = (
            ("\u00a0" + "a" * 31 + "\u2003", 1, b""),
            ("\u00a0" + "a" * 32 + "\u3000", 0, b""),
            ("", 0, None),
        )
        for value, code, output in cases:
            with self.subTest(value=value):
                self.write_env(f"COMPOSE_PROJECT_NAME=env-test\nAGENTCC_MCP_STATE_KEYS={value}\n")
                result = self.run_bash(
                    'set -uo pipefail\ncd "$1"\n'
                    'source "$2/bin/lib/env.sh"\nsource "$2/bin/lib/secrets.sh"\n'
                    "warn() { :; }\nprepare_mcp_state_keys\n"
                )
                self.assertEqual(result.returncode, code, result.stderr.decode(errors="replace"))
                if output is None:
                    self.assertRegex(result.stdout.decode(), r"^[0-9a-f]{64}$")
                else:
                    self.assertEqual(result.stdout, output)

    def test_special_characters_replace_every_line_with_one_that_reads_back(self):
        for index, (value, written) in enumerate(SPECIAL_VALUES):
            with self.subTest(case=index):
                # One TOKEN line takes the first one's place; the later one,
                # which Compose would otherwise read, goes.
                self.write_env("A=1\nTOKEN=CHANGEME-one\nB=two\nTOKEN=CHANGEME-two\nC=3")
                self.record.write_text("")
                result = self.set_env_var("TOKEN", value)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertTrue(
                    self.env_file.read_text() == f"A=1\nTOKEN={written}\nB=two\nC=3\n"
                )
                self.assert_not_in_any_argv(value, "the value")
                self.assert_not_in_any_argv(written, "the written value")
                self.assert_private_and_clean()
                self.assertTrue(self.env_value("TOKEN") == value.encode())

    def test_special_characters_are_appended_as_a_line_that_reads_back(self):
        for index, (value, written) in enumerate(SPECIAL_VALUES):
            with self.subTest(case=index):
                # The last line has no newline; the new line must not join it.
                self.write_env("A=1\nTOKENS=other")
                self.record.write_text("")
                result = self.set_env_var("TOKEN", value)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertTrue(
                    self.env_file.read_text() == f"A=1\nTOKENS=other\nTOKEN={written}\n"
                )
                self.assert_not_in_any_argv(value, "the value")
                self.assert_not_in_any_argv(written, "the written value")
                self.assert_private_and_clean()
                self.assertTrue(self.env_value("TOKEN") == value.encode())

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
            'printf() { if [[ "${1-}" == "%s" ]]; then kill -TERM "$BASHPID"; fi; builtin printf "$@"; }\n'
            'set_env_var TOKEN "$ENV_TEST_VALUE"; echo "rc=$?"\n',
            value="fake-value",
        )
        self.assertIn(b"rc=", result.stdout + result.stderr)
        self.assertEqual(self.env_file.read_text(), "A=1\n")
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [".env"])

    def test_bad_names_are_refused_without_changes(self):
        before = "A=1\nTOKEN=kept\n"
        for index, name in enumerate(("BAD-NAME", "", "A=B", "1TOKEN")):
            with self.subTest(case=index):
                self.write_env(before)
                result = self.set_env_var(name, "fake-value")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"set_env_var: invalid variable name", result.stderr)
                self.assertEqual(self.env_file.read_text(), before)
                self.assert_private_and_clean()

    def test_an_unreadable_env_file_is_left_unchanged(self):
        # set_env_var cannot read the existing lines, so it must fail rather
        # than replace the file with the new entry alone.
        if os.geteuid() == 0:
            self.skipTest("root can read a mode 000 file")
        before = b"A=1\nTOKEN=kept\nB=2\n"
        self.env_file.write_bytes(before)
        self.env_file.chmod(0o000)
        self.addCleanup(self.env_file.chmod, 0o600)
        result = self.set_env_var("TOKEN", "fake-value")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o000)
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [".env"])
        self.env_file.chmod(0o600)
        self.assertEqual(self.env_file.read_bytes(), before)

    def test_multiline_values_are_written_escaped_on_one_line(self):
        # A value with CR or LF is not refused: it is written in double quotes
        # as \r and \n, as Compose reads them, so the entry stays on one line.
        cases = (
            ("fake-first\nfake-second", b'"fake-first\\nfake-second"'),
            ("fake-value\n", b'"fake-value\\n"'),
            ("fake-cr\r\nfake-lf", b'"fake-cr\\r\\nfake-lf"'),
        )
        for index, (value, written) in enumerate(cases):
            with self.subTest(case=index):
                self.write_env("A=1\nTOKEN=kept\nB=2\n")
                self.record.write_text("")
                result = self.set_env_var("TOKEN", value)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertEqual(self.env_file.read_bytes(), b"A=1\nTOKEN=" + written + b"\nB=2\n")
                self.assert_not_in_any_argv(value, "the value")
                self.assert_private_and_clean()
                self.assertEqual(self.env_value("TOKEN"), value.encode())


if __name__ == "__main__":
    unittest.main()
