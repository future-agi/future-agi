"""Staff build diagnosis of provider configuration failures."""

import pytest

from simulate.services.harness_build_diagnosis import diagnose_build_failure


@pytest.mark.parametrize(
    "alk_code",
    [
        "provider_import_public_capability_ambiguous",
        "provider_import_public_capability_invalid",
        "provider_lifecycle_connector_mismatch",
        "provider_tool_implementation_missing",
    ],
)
def test_a_provider_config_code_in_the_message_is_a_config_issue(alk_code):
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "repair_exhausted",
            "message": f"failed real-runtime validation: {alk_code}: detail",
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_config"
    assert diagnosis["code"] == alk_code


def test_another_code_does_not_read_the_message():
    diagnosis = diagnose_build_failure(
        {
            "domain": "infrastructure",
            "code": "guest_crashed",
            "message": "provider_tool_implementation_missing: detail",
        }
    )

    assert diagnosis is None or diagnosis["owner"] != "agent_config"


def test_agent1_world_door_failure_is_diagnosed_as_infrastructure():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": (
                "failed real-runtime validation: ProcessRuntimeError: "
                "depends_on/spawn_failed (world-door): [Errno 13] Permission denied: "
                "'/work/runtime-validation-a1b2c3/world_door.py'"
            ),
            "details": {
                "harness_failure": {
                    "domain": "agent",
                    "code": "compose_dependency_exited",
                    "process": "world-door",
                },
                "guest_log_tail": (
                    "PermissionError: [Errno 13] Permission denied: "
                    "'/work/runtime-validation-a1b2c3/world_door.py'"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "infrastructure"


def test_agent4_venv_os_error_13_is_diagnosed_as_infrastructure():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "failed real-runtime validation: agent exited before ready",
            "details": {
                "guest_log_tail": (
                    "error: Failed to spawn: "
                    "'/work/runtime-validation-9f8e7d/.venv/bin/uvicorn' "
                    "(Permission denied (os error 13))"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "infrastructure"


def test_user_source_permission_denied_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "PermissionError: [Errno 13] Permission denied: '/work/source/app.py'",
            "details": {
                "guest_log_tail": "PermissionError: [Errno 13] Permission denied: '/work/source/app.py'",
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_bundle_secret_material_detected_in_message_diagnoses_sealing_secret():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "sealing",
            "code": "build_failed",
            "cause": "unknown",
            "message": (
                "BundleError: bundle_secret_material_detected: "
                "data/examples.json: public_material_unreviewed_match"
            ),
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "bundle_secret_material_detected"
    assert "hardcoded secret" in diagnosis["title"].lower()
    assert "data/examples.json" in (diagnosis["evidence_excerpt"] or "")
    assert "placeholder" in diagnosis["action_hint"].lower()
    assert "cannot approve" in diagnosis["action_hint"].lower()


def test_bundle_secret_material_detected_by_code_without_text_pattern():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "sealing",
            "code": "bundle_secret_material_detected",
            "cause": "unknown",
            "message": "public_material_unreviewed_match",
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "bundle_secret_material_detected"
    assert "hardcoded secret" in diagnosis["title"].lower()
    assert "Environment values" in diagnosis["action_hint"]
    assert "cannot approve" in diagnosis["action_hint"].lower()


def test_bundle_secret_file_forbidden_diagnoses_restricted_file():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "sealing",
            "code": "build_failed",
            "cause": "unknown",
            "message": "BundleError: bundle_secret_file_forbidden: .env",
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "bundle_secret_file_forbidden"
    assert "secret file" in diagnosis["title"].lower()
    assert ".env" in (diagnosis["evidence_excerpt"] or "")
    assert "Environment values" in diagnosis["action_hint"]


def test_generated_runtime_secret_material_detected_preserves_code_and_guidance():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": (
                "GeneratedRuntimeError: generated_runtime_secret_material_detected: "
                '{"files": ["fake_data.py"], "total": 1}'
            ),
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "generated_runtime_secret_material_detected"
    assert "hardcoded secret" in diagnosis["title"].lower()
    assert "fake_data.py" in (diagnosis["evidence_excerpt"] or "")
    assert "placeholder" in diagnosis["action_hint"].lower()


@pytest.mark.parametrize(
    ("code", "log_line"),
    [
        (
            "dependency_install_failed",
            "npm ERR! network request to https://registry.npmjs.org/express failed, reason: getaddrinfo ENOTFOUND registry.npmjs.org",
        ),
        (
            "build_failed",
            "npm error code ECONNREFUSED: connect ECONNREFUSED 104.16.0.35:443 https://registry.npmjs.org/zod",
        ),
        (
            "dependency_install_failed",
            "ERR_PNPM_FETCH_403 GET https://registry.npmjs.org/@scope/pkg: Forbidden - 403",
        ),
        (
            "source_build_failed",
            "403 Client Error: Forbidden for url: https://pypi.org/simple/requests/",
        ),
        (
            "dependency_install_failed",
            "uv sync failed: Failed to download from https://files.pythonhosted.org/packages/foo.whl: ProxyError: Tunneling socket could not be established",
        ),
    ],
)
def test_package_install_network_refusal_is_classified_as_environment(code, log_line):
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": code,
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": log_line,
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert diagnosis["title"] != "Issue in your agent code"
    assert (
        "network" in diagnosis["title"].lower()
        or "egress" in diagnosis["title"].lower()
    )
    assert "allowed_egress_domains" in diagnosis["action_hint"]
    assert diagnosis["evidence_excerpt"] is not None


def test_explicit_egress_blocked_during_npm_install_is_environment_with_hosts():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "egress_blocked",
            "cause": "egress_blocked",
            "message": "npm ERR! code E403",
            "details": {
                "blocked_hosts": ["registry.npmjs.org", "registry.yarnpkg.com"],
                "process_logs": "npm ERR! 403 Forbidden - GET https://registry.npmjs.org/express",
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert diagnosis["code"] == "egress_blocked"
    assert "registry.npmjs.org" in diagnosis["message"]
    assert "registry.yarnpkg.com" in diagnosis["message"]
    assert "allowed_egress_domains" in diagnosis["action_hint"]


def test_package_install_not_found_404_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "npm ERR! code E404",
            "details": {
                "process_logs": "npm ERR! 404 Not Found - GET https://registry.npmjs.org/definitely-nonexistent-pkg-xyz",
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["title"] == "Issue in your agent code"


def test_package_install_network_refusal_redacts_secrets_from_excerpt():
    secret = "npm_SuperSecretRegistryToken1234567890"
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "dependency install failed",
            "details": {
                "process_logs": f"npm ERR! 403 Forbidden https://registry.npmjs.org/pkg?token={secret}",
            },
        },
        secret_values=(secret,),
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert secret not in (diagnosis["evidence_excerpt"] or "")
    assert secret not in diagnosis["message"]


def test_loopback_econnrefused_with_agent_exited_before_ready_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "starting",
            "code": "agent_exited_before_ready",
            "cause": "agent_exited_before_ready",
            "message": "Agent exited before ready",
            "details": {
                "process_logs": (
                    "npm error code 1\n"
                    "Error: connect ECONNREFUSED 127.0.0.1:5432\n"
                    "    at TCPConnectWrap.afterConnect [as oncomplete] (node:net:1607:16)"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["cause"] == "agent_exited_before_ready"
    assert diagnosis["title"] == "Your agent crashed during startup"


def test_succeeded_install_pip_retry_warning_followed_by_agent_code_error_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "build/build_failed (agent): SyntaxError in app.py",
            "details": {
                "process_logs": (
                    "WARNING: Retrying (Retry(total=4, connect=None)) after connection "
                    "broken by 'NewConnectionError': Failed to establish a new connection "
                    "to https://pypi.org/simple/requests/\n"
                    "Successfully installed requests-2.32.3\n"
                    '  File "app.py", line 12\n'
                    "SyntaxError: invalid syntax"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["title"] == "Issue in your agent code"
    assert "SyntaxError" in (diagnosis["evidence_excerpt"] or "")


def test_guest_crashed_infrastructure_with_installer_words_stays_infrastructure():
    diagnosis = diagnose_build_failure(
        {
            "domain": "infrastructure",
            "stage": "building",
            "code": "guest_crashed",
            "cause": "guest_crashed",
            "message": "Guest VM crashed unexpectedly",
            "details": {
                "process_logs": (
                    "npm install running\n"
                    "connect ECONNREFUSED 104.16.0.35:443 https://registry.npmjs.org/zod"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "infrastructure"
    assert diagnosis["title"] == "Temporary build infrastructure issue"


def test_private_registry_403_credentials_failure_is_agent_config():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "npm ERR! 403 Forbidden - GET https://npm.pkg.github.com/@acme/private-pkg "
                    "- Unable to authenticate, your authentication token seems to be invalid"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_config"
    assert "authentication" in diagnosis["title"].lower()
    assert "allowed_egress_domains" not in diagnosis["action_hint"]


def test_explicit_egress_blocked_does_not_fallback_to_unrelated_agent_code_excerpt():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "egress_blocked",
            "cause": "egress_blocked",
            "message": "Blocked outbound request",
            "details": {
                "blocked_hosts": ["api.example.com"],
                "process_logs": '  File "app.py", line 3\nSyntaxError: invalid syntax',
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert diagnosis["code"] == "egress_blocked"
    assert diagnosis["evidence_excerpt"] is None


def test_loopback_econnrefused_on_dependency_install_failed_unknown_cause_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "npm ERR! connect ECONNREFUSED 127.0.0.1:5432 "
                    "https://registry.npmjs.org/express"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["title"] == "Issue in your agent code"


def test_npm_warn_transient_network_followed_by_type_error_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "build/build_failed (agent): TypeError during build",
            "details": {
                "process_logs": (
                    "npm warn registry Unexpected warning for https://registry.npmjs.org/: "
                    "request failed, reason: getaddrinfo EAI_AGAIN registry.npmjs.org\n"
                    "added 42 packages in 2s\n"
                    "TypeError: Cannot read properties of undefined (reading 'foo')"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["title"] == "Issue in your agent code"


def test_blocked_hosts_does_not_classify_internal_compose_service_refusal_as_egress():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "blocked_hosts": ["pypi.org"],
                "process_logs": (
                    "Error: connect ECONNREFUSED 10.0.0.5:5432\n"
                    "getaddrinfo ENOTFOUND db"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["title"] == "Issue in your agent code"


def test_dependency_not_ready_in_time_not_preempted_by_installer_words():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "starting",
            "code": "dependency_install_failed",
            "cause": "dependency_not_ready_in_time",
            "message": "Dependency postgres did not become ready",
            "details": {
                "process_logs": (
                    "npm ERR! network request to https://registry.npmjs.org/express "
                    "failed, reason: getaddrinfo ENOTFOUND registry.npmjs.org"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["cause"] == "dependency_not_ready_in_time"


def test_proxy_tunnel_failure_through_loopback_proxy_is_still_classified_as_environment():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "ProxyError: Tunnel connection failed: 403 Forbidden "
                    "(proxy 127.0.0.1:3128)"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert "allowed_egress_domains" in diagnosis["action_hint"]
    assert "127.0.0.1:3128" in (diagnosis["evidence_excerpt"] or "")


def test_public_registry_403_with_auth_credentials_wording_stays_agent_config():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "npm ERR! 403 Forbidden - GET https://registry.npmjs.org/@acme/pkg "
                    "- Unable to authenticate, your authentication token seems to be invalid"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_config"
    assert "authentication" in diagnosis["title"].lower()


def test_multiline_pip_retry_followed_by_no_matching_distribution_is_environment():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "WARNING: Retrying (Retry(total=4, connect=None)) after connection "
                    "broken by 'NewConnectionError': Failed to establish a new connection "
                    ": /simple/requests/\n"
                    "ERROR: Could not find a version that satisfies the requirement requests\n"
                    "ERROR: No matching distribution found for requests"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert "allowed_egress_domains" in diagnosis["action_hint"]
    assert "No matching distribution found" in (diagnosis["evidence_excerpt"] or "")


def test_multiline_uv_request_error_with_dns_cause_is_environment():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "error sending request for url (https://pypi.org/simple/requests/)\n"
                    "Caused by: dns error"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "environment"
    assert "allowed_egress_domains" in diagnosis["action_hint"]
    assert "dns error" in (diagnosis["evidence_excerpt"] or "")


def test_pip_recovered_retry_followed_by_version_pin_mismatch_stays_agent_code():
    """A recovered pip retry followed by a version-pin error with available versions stays agent_code."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "WARNING: Retrying (Retry(total=4, connect=None)) after connection "
                    "broken by 'NewConnectionError': Failed to establish a new connection "
                    ": /simple/requests/\n"
                    "ERROR: Could not find a version that satisfies the requirement "
                    "foo==9.9 (from versions: 1.0, 2.0)\n"
                    "ERROR: No matching distribution found for foo==9.9"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_pip_retry_for_same_package_with_available_versions_stays_agent_code():
    """Even for the same package, non-empty '(from versions: ...)' proves index reachability."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "WARNING: Retrying (Retry(total=4, connect=None)) after connection "
                    "broken by 'NewConnectionError': Failed to establish a new connection "
                    ": /simple/foo/\n"
                    "ERROR: Could not find a version that satisfies the requirement "
                    "foo==9.9 (from versions: 1.0, 2.0)\n"
                    "ERROR: No matching distribution found for foo==9.9"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_pnpm_recovered_retry_warn_followed_by_type_error_stays_agent_code():
    """pnpm transient WARN ... Will retry is non-fatal when build later fails with TypeError."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "build/build_failed (agent): pnpm build failed",
            "details": {
                "process_logs": (
                    " WARN  GET https://registry.npmjs.org/zod error (EAI_AGAIN). "
                    "Will retry in 10 seconds.\n"
                    "TypeError: Cannot read properties of undefined (reading 'parse')"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_yarn_warning_followed_by_type_error_stays_agent_code():
    """yarn warning lines are treated as non-fatal when build later fails with TypeError."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "build/build_failed (agent): yarn build failed",
            "details": {
                "process_logs": (
                    'warning Request failed "https://registry.yarnpkg.com/zod" (EAI_AGAIN)\n'
                    "TypeError: Cannot read properties of undefined (reading 'parse')"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_reversed_scan_prefers_later_refusal_line_over_earlier_one():
    """Reversed scan picks the final matching refusal line rather than an earlier one."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "npm ERR! network request to https://registry.npmjs.org/zod failed, "
                    "reason: getaddrinfo ENOTFOUND registry.npmjs.org\n"
                    "npm ERR! 403 Forbidden - GET https://registry.npmjs.org/@acme/pkg "
                    "- Unable to authenticate, your authentication token seems to be invalid"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_config"
    assert "authentication" in diagnosis["title"].lower()


def test_infrastructure_domain_guard_does_not_classify_install_enotfound_as_egress():
    """Guard at domain == 'infrastructure' prevents reclassifying infra failures as egress."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "infrastructure",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "npm ERR! network request to https://registry.npmjs.org/zod failed, "
                    "reason: getaddrinfo ENOTFOUND registry.npmjs.org"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] != "environment"
    assert diagnosis["title"] != "Package download blocked by sandbox network policy"


def test_build_timeout_guard_does_not_classify_install_enotfound_as_egress():
    """Guard on build timeout text prevents reclassifying timed-out builds as egress."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "The harness did not finish the build in time",
            "details": {
                "process_logs": (
                    "npm ERR! network request to https://registry.npmjs.org/zod failed, "
                    "reason: getaddrinfo ENOTFOUND registry.npmjs.org"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["title"] != "Package download blocked by sandbox network policy"


def test_harness_internal_guard_does_not_classify_install_enotfound_as_egress():
    """Guard on harness_internal text prevents reclassifying internal crashes as egress."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "StoreError: no_world_role while preparing workspace",
            "details": {
                "process_logs": (
                    "npm ERR! network request to https://registry.npmjs.org/zod failed, "
                    "reason: getaddrinfo ENOTFOUND registry.npmjs.org"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] != "environment"
    assert diagnosis["title"] != "Package download blocked by sandbox network policy"


def test_pip_successfully_installed_stops_backward_retry_scan():
    """A 'Successfully installed' line stops backward scan so an earlier retry is ignored."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "process_logs": (
                    "WARNING: Retrying (Retry(total=4, connect=None)) after connection "
                    "broken by 'NewConnectionError': Failed to establish a new connection "
                    ": /simple/requests/\n"
                    "Successfully installed requests-2.32.3\n"
                    "ERROR: Could not find a version that satisfies the requirement requests (from versions: none)\n"
                    "ERROR: No matching distribution found for requests"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_public_registry_403_with_auth_wording_and_blocked_hosts_stays_agent_config():
    """Explicit registry auth wording on a 403 stays agent_config even when blocked_hosts is set."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "dependency_install_failed",
            "cause": "unknown",
            "message": "Installing dependencies failed",
            "details": {
                "blocked_hosts": ["pypi.org"],
                "process_logs": (
                    "ERROR: 403 Forbidden - GET https://pypi.org/simple/private-pkg/ "
                    "- Unable to authenticate, your authentication token seems to be invalid"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_config"
    assert "authentication" in diagnosis["title"].lower()


def test_nonfatal_pip_connection_error_before_successful_install_and_import_error_stays_agent_code():
    """R1: non-fatal pip fetch warning before Successfully installed + ImportError stays agent_code."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "Build failed",
            "details": {
                "process_logs": (
                    "Could not fetch URL https://pypi.org/simple/pip/: "
                    "There was a problem confirming the ssl certificate: "
                    "Failed to establish a new connection - skipping\n"
                    "Successfully installed fastapi-0.115.0\n"
                    "Traceback (most recent call last):\n"
                    '  File "/app/main.py", line 1, in <module>\n'
                    "ImportError: attempted relative import with no known parent package"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert "ImportError" in (diagnosis.get("evidence_excerpt") or "")


def test_nonfatal_pip_connection_error_before_successful_install_with_agent_process_message_stays_agent_code():
    """R1 with build/build_failed (agent) message stays agent_code."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "unknown",
            "cause": "unknown",
            "message": "build/build_failed (agent): exited 1",
            "details": {
                "process_logs": (
                    "Could not fetch URL https://pypi.org/simple/pip/: "
                    "Failed to establish a new connection - skipping\n"
                    "Successfully installed fastapi-0.115.0\n"
                    "Traceback (most recent call last):\n"
                    '  File "/app/main.py", line 1, in <module>\n'
                    "ImportError: attempted relative import with no known parent package"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert "ImportError" in (diagnosis.get("evidence_excerpt") or "")


def test_tolerated_pip_self_upgrade_failure_before_successful_install_and_import_error_stays_agent_code():
    """R2: tolerated pip -U pip failure before Successfully installed + ImportError stays agent_code."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "build/build_failed (agent): exited 1",
            "details": {
                "process_logs": (
                    "WARNING: Retrying (Retry(total=4, connect=None)) after connection "
                    "broken by 'NewConnectionError': Failed to establish a new connection: /simple/pip/\n"
                    "ERROR: Could not find a version that satisfies the requirement pip (from versions: none)\n"
                    "ERROR: No matching distribution found for pip\n"
                    "Successfully installed fastapi-0.115.0 uvicorn-0.30.0\n"
                    "Traceback (most recent call last):\n"
                    '  File "/app/main.py", line 1, in <module>\n'
                    "ImportError: attempted relative import with no known parent package"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert "ImportError" in (diagnosis.get("evidence_excerpt") or "")


def test_import_error_without_network_lines_control_stays_agent_code():
    """Control: ImportError logs without network lines stay agent_code."""
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "building",
            "code": "build_failed",
            "cause": "unknown",
            "message": "build/build_failed (agent): exited 1",
            "details": {
                "process_logs": (
                    "Traceback (most recent call last):\n"
                    '  File "/app/main.py", line 1, in <module>\n'
                    "ImportError: attempted relative import with no known parent package"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert "ImportError" in (diagnosis.get("evidence_excerpt") or "")


def test_npm_and_uv_install_success_boundaries_ignore_earlier_network_refusal():
    """npm 'added N packages' and uv 'Installed N packages' stop earlier network refusals."""
    for success_line in ("added 42 packages in 2s", "Installed 5 packages in 180ms"):
        diagnosis = diagnose_build_failure(
            {
                "domain": "environment",
                "stage": "building",
                "code": "build_failed",
                "cause": "unknown",
                "message": "build/build_failed (agent): exited 1",
                "details": {
                    "process_logs": (
                        "error sending request for url (https://pypi.org/simple/foo/)\n"
                        "Caused by: dns error: failed to lookup address information\n"
                        f"{success_line}\n"
                        "TypeError: Cannot read properties of undefined (reading 'start')"
                    ),
                },
            }
        )

        assert diagnosis is not None
        assert diagnosis["owner"] == "agent_code"
        assert "TypeError" in (diagnosis.get("evidence_excerpt") or "")


_ALL_RUNTIME_NODE_CODES = (
    "runtime_node_command_required",
    "runtime_node_entrypoint_outside_workdir",
    "runtime_node_http_interface_required",
    "runtime_node_launcher_mismatch",
    "runtime_node_layout_unsupported",
    "runtime_node_lock_required",
    "runtime_node_manifest_invalid",
    "runtime_node_manifest_unsafe",
    "runtime_node_option_unsupported",
    "runtime_node_package_manager_mismatch",
    "runtime_node_package_manager_missing",
    "runtime_node_package_manager_unpinned",
    "runtime_node_pnpm_config_dependencies_unsupported",
    "runtime_node_pnpm_node_version_unsupported",
    "runtime_node_python_options_invalid",
    "runtime_node_script_missing",
    "runtime_node_version_unsupported",
    "runtime_node_workdir_outside_source",
    "runtime_node_workspace_unbuilt",
    "runtime_node_yarn_env_files_unsupported",
    "runtime_node_yarn_plugins_unsupported",
)


@pytest.mark.parametrize("node_code", _ALL_RUNTIME_NODE_CODES)
def test_every_runtime_node_code_gets_distinct_actionable_diagnosis_by_code(node_code):
    from simulate.services.harness_build_diagnosis import _RUNTIME_NODE_GENERIC_MESSAGE

    diagnosis = diagnose_build_failure(
        {
            "code": node_code,
            "message": f"{node_code}: detailed author refusal",
            "details": {},
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == node_code
    assert diagnosis["title"] != "Issue in your agent code"
    assert diagnosis["message"] != _RUNTIME_NODE_GENERIC_MESSAGE
    assert diagnosis["action_hint"]
    assert diagnosis["evidence_excerpt"] is not None
    assert node_code in diagnosis["evidence_excerpt"]


@pytest.mark.parametrize("node_code", _ALL_RUNTIME_NODE_CODES)
def test_every_runtime_node_code_in_validation_message_maps_to_specific_diagnosis(
    node_code,
):
    from simulate.services.harness_build_diagnosis import _RUNTIME_NODE_GENERIC_MESSAGE

    diagnosis = diagnose_build_failure(
        {
            "code": "authoring_runtime_validation_failed",
            "message": f"runtime validation failed: {node_code}: fix required",
            "details": {},
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == node_code
    assert diagnosis["message"] != _RUNTIME_NODE_GENERIC_MESSAGE
    assert diagnosis["action_hint"]


def test_runtime_node_diagnoses_have_unique_messages_and_fallback_for_unknown():
    from simulate.services.harness_build_diagnosis import (
        _RUNTIME_NODE_DIAGNOSES,
        _RUNTIME_NODE_GENERIC_MESSAGE,
    )

    assert set(_ALL_RUNTIME_NODE_CODES) == set(_RUNTIME_NODE_DIAGNOSES)
    messages = [spec[1] for spec in _RUNTIME_NODE_DIAGNOSES.values()]
    assert len(messages) == len(set(messages))

    unknown = diagnose_build_failure(
        {
            "code": "runtime_node_future_unmapped_code",
            "message": "runtime_node_future_unmapped_code: new refusal",
            "details": {},
        }
    )
    assert unknown is not None
    assert unknown["owner"] == "agent_code"
    assert unknown["code"] == "runtime_node_future_unmapped_code"
    assert unknown["message"] == _RUNTIME_NODE_GENERIC_MESSAGE
