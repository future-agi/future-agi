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
        "Error: ERR_DLOPEN_FAILED: cannot open shared object file",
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
