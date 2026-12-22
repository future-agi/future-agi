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
        "Error: prebuild-install warn install No prebuilt binaries found",
        "Error: node-gyp-build failed to load native addon",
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
    assert "pure-JavaScript" in result["action_hint"]
    assert result["evidence_excerpt"] is not None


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
            "committed lockfile",
            "pnpm-lock.yaml",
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
    assert len(_RUNTIME_NODE_CODE_DIAGNOSES) >= 20
    for code_name, (msg, hint) in _RUNTIME_NODE_CODE_DIAGNOSES.items():
        assert code_name.startswith("runtime_node_")
        assert msg.strip()
        assert hint.strip()
