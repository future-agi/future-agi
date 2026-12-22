"""Unit tests for Node.js native-addon and runtime_node_* build diagnosis."""

import pytest

from simulate.services.harness_build_diagnosis import (
    _RUNTIME_NODE_CODE_DIAGNOSES,
    diagnose_build_failure,
)


@pytest.mark.parametrize(
    "log_line",
    [
        "Error: Could not locate the bindings file. Tried: /work/source/node_modules/better-sqlite3/build/better_sqlite3.node",
        "Error: Cannot find module '/work/source/node_modules/bcrypt/lib/binding/napi-v3/bcrypt_lib.node'",
        "Error: No native build was found for platform=linux arch=x64 runtime=node",
        (
            "> agent@1.0.0 start\n"
            "> node server.js\n"
            "Error: Could not locate the bindings file. Tried:\n"
            " -> /work/source/node_modules/better-sqlite3/build/better_sqlite3.node\n"
            "    at bindings (/work/source/node_modules/bindings/bindings.js:126:9)\n"
            "Node.js v22.18.0\n"
            "npm ERR! code ELIFECYCLE\n"
            "npm error Lifecycle script `start` failed with error:\n"
            "npm error command failed"
        ),
        (
            "yarn run v1.22.22\n"
            "$ node server.js\n"
            "Error: Cannot find module '/work/source/node_modules/sqlite3/build/Release/node_sqlite3.node'\n"
            "    at Module._resolveFilename (node:internal/modules/cjs/loader:1249:15)\n"
            "error Command failed with exit code 1."
        ),
        (
            "> agent@1.0.0 start /work/source\n"
            "> node server.js\n"
            "Error: No native build was found for platform=linux arch=x64 runtime=node abi=127 uv=1 libc=glibc node=22.18.0\n"
            "    at load.resolve (/work/source/node_modules/node-gyp-build/node-gyp-build.js:60:9)\n"
            "ELIFECYCLE Command failed with exit code 1."
        ),
    ],
)
def test_native_addon_missing_binding_diagnosed_as_environment_limitation(log_line):
    result = diagnose_build_failure(
        {
            "code": "agent_exited_before_ready",
            "cause": "agent_exited_before_ready",
            "message": "Agent process exited before readiness check passed.",
            "details": {"process_logs": {"agent": log_line}},
        }
    )

    assert result is not None
    assert result["owner"] == "environment"
    assert result["code"] == "node_native_addon_unsupported"
    assert "--ignore-scripts" in result["message"]
    assert "bcrypt 6" in result["action_hint"]
    assert "pure-JavaScript" in result["action_hint"]
    assert "Dockerfile" not in result["action_hint"]
    assert result["evidence_excerpt"] is not None


@pytest.mark.parametrize(
    "log_text",
    [
        (
            "npm warn deprecated prebuild-install@7.1.3: No longer maintained\n"
            "TypeError: Cannot read properties of undefined (reading 'foo')\n"
            "    at /work/source/server.js:12:5"
        ),
        (
            "npm warn deprecated node-gyp-build@4.0.0: Upgrade recommended\n"
            "TypeError: Cannot read properties of undefined (reading 'bar')\n"
            "    at /work/source/server.js:20:3"
        ),
        (
            "optional bufferutil unavailable (No native build was found), using JS fallback\n"
            "TypeError: Cannot read properties of undefined (reading 'baz')"
        ),
    ],
)
def test_non_fatal_native_mentions_do_not_shadow_agent_type_error(log_text):
    result = diagnose_build_failure(
        {
            "code": "agent_exited_before_ready",
            "cause": "agent_exited_before_ready",
            "message": "Agent process exited before readiness check passed.",
            "details": {"process_logs": {"agent": log_text}},
        }
    )

    assert result is not None
    assert result["owner"] == "agent_code"
    assert result["code"] == "agent_exited_before_ready"
    assert "unhandled error" in result["message"]


def test_npm_warn_prebuild_install_does_not_shadow_egress_blocked():
    result = diagnose_build_failure(
        {
            "code": "egress_blocked",
            "cause": "egress_blocked",
            "message": "Blocked request to api.example.com",
            "details": {
                "blocked_hosts": ["api.example.com"],
                "process_logs": {
                    "agent": (
                        "npm warn deprecated prebuild-install@7.1.3: No longer maintained\n"
                        "egress_blocked: api.example.com"
                    )
                },
            },
        }
    )

    assert result is not None
    assert result["code"] == "egress_blocked"
    assert "api.example.com" in result["message"]


def test_npm_warn_prebuild_install_does_not_shadow_private_registry_403():
    result = diagnose_build_failure(
        {
            "code": "dependency_install_failed",
            "message": "npm install failed",
            "details": {
                "process_logs": {
                    "build": (
                        "npm warn deprecated prebuild-install@7.1.3: No longer maintained\n"
                        "npm ERR! code E403\n"
                        "npm ERR! 403 Forbidden - GET https://npm.pkg.github.com/@acme/private-pkg"
                    )
                }
            },
        }
    )

    assert result is not None
    assert result["owner"] == "agent_config"
    assert "private registry token" in result["action_hint"].lower()


def test_customer_local_node_addon_file_still_blames_agent_code():
    result = diagnose_build_failure(
        {
            "code": "agent_exited_before_ready",
            "cause": "agent_exited_before_ready",
            "message": "Agent process exited.",
            "details": {
                "process_logs": {
                    "agent": "Error: Cannot find module './native/addon.node'",
                }
            },
        }
    )

    assert result is not None
    assert result["owner"] == "agent_code"
    assert result["code"] == "agent_exited_before_ready"
    assert "missing a Node.js module" in result["message"]


def test_local_node_dlopen_failed_is_not_blamed_on_npm_install_scripts():
    result = diagnose_build_failure(
        {
            "code": "agent_exited_before_ready",
            "cause": "agent_exited_before_ready",
            "message": "Agent process exited.",
            "details": {
                "process_logs": {
                    "agent": (
                        "Error: /work/source/native/addon.node: file too short\n"
                        "    at Object..node (node:internal/modules/cjs/loader:1703:18)\n"
                        "  code: 'ERR_DLOPEN_FAILED'"
                    )
                }
            },
        }
    )

    assert result is not None
    assert result["code"] != "node_native_addon_unsupported"
    assert result["owner"] == "agent_code"


_CAUGHT_ADDON_PREFIX = (
    "Error: Could not locate the bindings file. Tried:\n"
    " -> /work/source/node_modules/better-sqlite3/build/better_sqlite3.node\n"
    "    at bindings (/work/source/node_modules/bindings/bindings.js:126:9)\n"
)


@pytest.mark.parametrize(
    (
        "failure_overrides",
        "later_log",
        "expected_owner",
        "expected_code",
        "expected_msg_fragment",
    ),
    [
        (
            {"code": "agent_exited_before_ready", "cause": "agent_exited_before_ready"},
            "Error: Cannot find module './missing-helper.js'\n    at Module._resolveFilename (node:internal/modules/cjs/loader:1249:15)",
            "agent_code",
            "agent_exited_before_ready",
            "missing a Node.js module",
        ),
        (
            {"code": "agent_exited_before_ready", "cause": "agent_exited_before_ready"},
            "Error: Cannot find module 'dotenv'\n    at Module._resolveFilename (node:internal/modules/cjs/loader:1249:15)",
            "agent_code",
            "agent_exited_before_ready",
            "missing a Node.js module",
        ),
        (
            {"code": "agent_exited_before_ready", "cause": "agent_exited_before_ready"},
            "Error: listen EADDRINUSE: address already in use 0.0.0.0:8000",
            "agent_code",
            "agent_exited_before_ready",
            "failed to bind",
        ),
        (
            {"code": "agent_exited_before_ready", "cause": "agent_exited_before_ready"},
            "ModuleNotFoundError: No module named 'flask'",
            "agent_code",
            "agent_exited_before_ready",
            "missing a Python dependency",
        ),
        (
            {"code": "agent_exited_before_ready", "cause": "agent_exited_before_ready"},
            "openai.AuthenticationError: Error code: 401 - Incorrect API key provided",
            "agent_code",
            "agent_exited_before_ready",
            "provider rejected",
        ),
        (
            {"code": "agent_exited_before_ready", "cause": "agent_exited_before_ready"},
            "Error: DATABASE_URL is required",
            "agent_code",
            "agent_exited_before_ready",
            "exited before passing its health/readiness check",
        ),
        (
            {
                "code": "dependency_not_ready_in_time",
                "cause": "dependency_not_ready_in_time",
            },
            'psql: error: ERROR:  relation "x" does not exist',
            "agent_code",
            "dependency_not_ready_in_time",
            "database schema or seed SQL failed",
        ),
        (
            {"code": "tool_not_bound", "cause": "tool_not_bound"},
            "",
            "agent_code",
            "tool_not_bound",
            "tools aren't in a shape",
        ),
        (
            {
                "code": "build_timeout",
                "domain": "infrastructure",
                "message": "The harness did not finish the build in time.",
            },
            "",
            "infrastructure",
            "build_timeout",
            "timed out",
        ),
    ],
)
def test_caught_addon_error_does_not_shadow_later_or_non_addon_failure(
    failure_overrides,
    later_log,
    expected_owner,
    expected_code,
    expected_msg_fragment,
):
    combined_log = (
        f"{_CAUGHT_ADDON_PREFIX}{later_log}" if later_log else _CAUGHT_ADDON_PREFIX
    )
    failure = {
        "message": "Agent process exited before readiness check passed.",
        **failure_overrides,
        "details": {
            "process_logs": {"agent": combined_log},
            "guest_log_tail": _CAUGHT_ADDON_PREFIX,
        },
    }

    result = diagnose_build_failure(failure)

    assert result is not None
    assert result["code"] != "node_native_addon_unsupported"
    assert result["owner"] == expected_owner
    assert result["code"] == expected_code
    assert (
        expected_msg_fragment.lower() in result["message"].lower()
        or expected_msg_fragment.lower() in result["title"].lower()
    )


def test_regular_missing_node_module_still_blames_agent_code():
    result = diagnose_build_failure(
        {
            "code": "agent_exited_before_ready",
            "message": "Agent process exited.",
            "details": {
                "process_logs": {
                    "agent": "Error: Cannot find module './missing-helper.js'",
                }
            },
        }
    )

    assert result is not None
    assert result["owner"] == "agent_code"
    assert result["code"] == "agent_exited_before_ready"
    assert "missing a Node.js module" in result["message"]


@pytest.mark.parametrize(
    ("node_code", "expected_msg_fragment", "expected_hint_fragment"),
    [
        (
            "runtime_node_lock_required",
            "missing, duplicated, unsupported, or does not match",
            "Keep exactly one of package-lock.json, pnpm-lock.yaml or yarn.lock",
        ),
        (
            "runtime_node_package_manager_unpinned",
            "unpinned package manager version",
            "pnpm@9.15.4",
        ),
        (
            "runtime_node_script_missing",
            "not defined",
            "scripts",
        ),
        (
            "runtime_node_workspace_unbuilt",
            "compiled output",
            "tsconfig.json",
        ),
        (
            "runtime_node_launcher_mismatch",
            "different package manager",
            "lockfile",
        ),
        (
            "runtime_node_option_unsupported",
            "runtime flag",
            "--env-file",
        ),
        (
            "runtime_node_version_unsupported",
            "declared Node.js version",
            "engines.node",
        ),
    ],
)
def test_runtime_node_codes_return_specific_message_and_action_hint(
    node_code, expected_msg_fragment, expected_hint_fragment
):
    result = diagnose_build_failure(
        {
            "code": "source_build_failed",
            "message": f"{node_code}: detailed reason from planner",
        }
    )

    assert result is not None
    assert result["owner"] == "agent_code"
    assert result["code"] == node_code
    assert expected_msg_fragment in result["message"]
    assert expected_hint_fragment in result["action_hint"]


def test_all_runtime_node_diagnoses_have_non_empty_message_and_hint():
    assert len(_RUNTIME_NODE_CODE_DIAGNOSES) >= 21
    for code_name, (msg, hint) in _RUNTIME_NODE_CODE_DIAGNOSES.items():
        assert code_name.startswith("runtime_node_")
        assert msg.strip()
        assert hint.strip()
