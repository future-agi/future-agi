"""Every refusal the ALK sandbox can return on the connect path reads as a
sentence that says what went wrong and what to do about it.

A code the user can fix names the field and the one action to take; a code only the
platform can cause says so and keeps the code for support; any other code gets a generic
sentence and its code, never the kit's own message.
"""

import hashlib
import re

import pytest

from simulate.services import harness_refusals
from simulate.services.harness_refusals import (
    configuration_refusal_sentence,
    our_side_sentence,
    refusal_sentence,
)

# Codes the user can fix on the page, as the kit sends them, with the value (a name the
# caller chose, never a secret) the sentence must keep.
USER_CODES = [
    ("github_repository_invalid", None),
    ("github_repository_url_must_point_to_repository_or_branch", None),
    ("github_ref_invalid", None),
    ("environment_values_limit_exceeded", None),
    # A name that fails the setting-name or relative-path check is left out.
    ("environment_name_invalid: MY-KEY", None),
    ("secret_reference_name_invalid: my key", None),
    ("unsafe source path: ../etc/passwd", None),
    ("environment_values_size_exceeded", None),
    ("environment_value_conflicts_with_secret_reference", None),
    (
        "environment_name_reserved: PATH (the name steers a process the runner starts, "
        "or is the runner's own; send the value under another name and read that name "
        "in the agent)",
        "PATH",
    ),
    ("environment_value_contains_nul: API_URL", "API_URL"),
    ("secret_alias_reserved: HOME", "HOME"),
    ("source may contain at most 5000 files", None),
    ("source exceeds the 50 MiB file or 200 MiB bundle limit", None),
    ("duplicate source path: app/main.py", "app/main.py"),
    (
        "config/.env.local may contain secrets; upload it through the .env control",
        "config/.env.local",
    ),
    ("uploaded source was not found", None),
    ("uploaded source is incomplete", None),
    ("sandbox_secret_reference_refused: OPENAI_API_KEY", "OPENAI_API_KEY"),
    (
        "connector_config_name_reserved: HTTP_PROXY (the name steers a process the runner "
        "starts, or is the runner's own; send the value under another name and read that "
        "name in the agent)",
        "HTTP_PROXY",
    ),
    ("secret_file_reference_unavailable_or_consumed", None),
    ("environment_name is invalid", None),
    ("environment_name is reserved", None),
    ("credential file may not exceed 5 MiB", None),
    ("credential file is empty", None),
    ("Google application credentials must be a valid JSON object", None),
]

# Codes only the platform's own request or sandbox deployment can cause.
PLATFORM_CODES = [
    "exactly_one_source_required",
    "provider_only_requires_connect_only_provider",
    "A subfolder needs the generic harness, which this job didn't ask for.",
    "github_commit_sha_required",
    "github_commit_sha_invalid",
    "A subfolder needs a GitHub repository to read it from.",
    "subfolder_requires_github_source",
    "github_ref_conflicts_with_repository_url",
    "source_locator_missing: archive",
    "one relative path is required per file",
    "source_id is invalid",
    "secret_file_reference_invalid",
    "provider_phone_requires_connect_only_voice",
    "phone_dialer_config_is_platform_owned",
    "retell_chat_environment_backed_not_supported",
    "environment_backed_requires_vapi_or_retell",
    "environment_backed_target_is_provision_output: assistant_id",
    "provider_lifecycle_manifest_must_be_source_relative",
    "provider_import_requires_vapi_or_retell",
    "provider_mode_only_supported_for_vapi_retell_or_phone_connect_only",
    "retry_domain_unsafe: provider",
    "retry_backoff_invalid",
    "target_model_must_be_nonempty_string",
    "public_material_admission_local_operator_required",
    "harness_job_version_unsupported: 9",
    "execution_manifest_invalid",
    "execution_manifest_duplicate_key",
    "execution_manifest_count_mismatch",
    "local_job_cannot_use_private_platform_github_source",
    "hosted_job_cannot_use_local_path",
    "image_source_not_hosted",
    "hosted_scenario_count_out_of_range",
    "hosted_isolation_must_be_dedicated_vm",
    "hosted_parallelism_exceeds_cpu",
    "local_only_not_hosted",
    "hosted_secret_manager_unsupported: OPENAI_API_KEY",
    "hosted_secret_purpose_invalid: OPENAI_API_KEY",
    "hosted_privileged_execution_forbidden",
    "hosted_runtime_control_forbidden",
    "hosted_source_must_be_read_only",
    "resolved_secret_forbidden: agent.secret_refs",
    "source_path must be an existing directory",
    "source_path is outside allowed roots",
    "sandbox_token_not_configured",
    "sandbox_vault_reference_unknown: OPENAI_API_KEY",
]


def _short_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@pytest.fixture
def logged(monkeypatch):
    seen = []

    class _Log:
        def error(self, event, **fields):
            seen.append(("error", event, fields))

        def warning(self, event, **fields):
            seen.append(("warning", event, fields))

    monkeypatch.setattr(harness_refusals, "logger", _Log())
    return seen


_SNAKE_CODE = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+){2,}\b")
_SECRET_FILE_SUFFIX = " may contain secrets; upload it through the .env control"


def _code_of(message):
    if message.endswith(_SECRET_FILE_SUFFIX):
        return "may contain secrets"
    return message.split(": ", 1)[0].split(" (", 1)[0]


@pytest.mark.parametrize(
    ("message", "value"), USER_CODES, ids=[_code_of(m)[:60] for m, _ in USER_CODES]
)
def test_a_code_the_user_can_fix_reads_as_what_failed_and_what_to_do(message, value):
    sentence = refusal_sentence(message)

    assert sentence != message
    # Two sentences at least: what went wrong, then the repair.
    assert sentence.endswith(".") and sentence.count(". ") >= 1
    assert not _SNAKE_CODE.search(sentence.replace(value or "\0", ""))
    if value is not None:
        assert value in sentence
    elif ": " in message:
        # A name that fails the check is left out, never echoed.
        assert message.split(": ", 1)[1].split(" (", 1)[0] not in sentence
    # The kit's own hint is replaced by the sentence's repair, never doubled.
    assert "steers a process the runner starts" not in sentence


def test_user_sentences_match_connect_ui_labels():
    for message, _ in USER_CODES:
        sentence = refusal_sentence(message)
        assert "Repository URL" not in sentence
        assert "Additional environment values" not in sentence

    for code in (
        "github_repository_invalid",
        "github_repository_url_must_point_to_repository_or_branch",
        "github_ref_invalid",
    ):
        assert "Repository link" in refusal_sentence(code)

    for message in (
        "config/.env.local may contain secrets; upload it through the .env control",
        "environment_values_limit_exceeded",
        "environment_values_size_exceeded",
        "environment_value_conflicts_with_secret_reference",
    ):
        assert "Environment variables" in refusal_sentence(message)


@pytest.mark.parametrize("message", PLATFORM_CODES, ids=lambda m: _code_of(m)[:60])
def test_a_code_only_the_platform_causes_says_so_never_says_retry_and_is_logged(
    message, logged
):
    sentence = refusal_sentence(message)

    assert sentence.startswith(
        "We couldn't start the check because of a problem on our side"
    )
    # Every our-side refusal is deterministic until we fix it, so never advise retry.
    assert "Try again" not in sentence and "try again" not in sentence
    # The brackets hold a clean slug, never a kit phrase.
    match = re.search(r"\(([^)]*)\)", sentence)
    assert match is not None
    shown = match.group(1)
    assert re.fullmatch(r"[a-z][a-z0-9_]*", shown)
    code = _code_of(message)
    if re.fullmatch(r"[a-z][a-z0-9_]*", code):
        assert shown == code
    assert sentence.endswith(".")
    # Only the validated code plus message length/hash go to the server log.
    assert logged == [
        (
            "error",
            "harness_sandbox_refusal_on_our_side",
            {
                "code": shown,
                "message_len": len(message),
                "message_sha256": _short_sha256(message),
            },
        )
    ]


def test_our_side_sentence_uses_the_no_retry_wording():
    sentence = our_side_sentence("sandbox_token_rejected")

    assert sentence == (
        "We couldn't start the check because of a problem on our side "
        "(sandbox_token_rejected). Trying again won't help until we fix it; "
        "contact support."
    )


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("a_code_the_kit_adds_later", "a_code_the_kit_adds_later"),
        ("a_code_the_kit_adds_later: SOME_NAME", "a_code_the_kit_adds_later"),
        (
            "livekit_connect_only_requires_agent_name",
            "livekit_connect_only_requires_agent_name",
        ),
        ("connect_only_requires_assistant_id", "connect_only_requires_assistant_id"),
        ("The sandbox said something new: sk-live-pasted-here", None),
        ("", None),
    ],
)
def test_an_unknown_code_gets_a_generic_sentence_never_the_kits_message(
    message, code, logged
):
    sentence = refusal_sentence(message)

    assert sentence.startswith("The agent sandbox refused this")
    assert ("(" + code + ")" in sentence) if code else "(" not in sentence
    if message and message != code:
        assert message not in sentence
    assert "SOME_NAME" not in sentence and "sk-live" not in sentence
    # Raw upstream prose never reaches server logs; only validated code and length/hash do.
    assert "SOME_NAME" not in repr(logged) and "sk-live" not in repr(logged)
    assert logged == [
        (
            "warning",
            "harness_sandbox_refusal_unknown",
            {
                "code": code,
                "message_len": len(message),
                "message_sha256": _short_sha256(message),
            },
        )
    ]


@pytest.mark.parametrize(
    "message",
    [
        "environment_value_contains_nul: " + "A" * 65,
        "environment_value_contains_nul: sk-live-0123456789",
        "secret_alias_reserved: bad name",
        "duplicate source path: /etc/passwd",
        "duplicate source path: app/../../secret",
        "duplicate source path: " + "a/" * 150 + "x",
    ],
)
def test_a_name_that_is_not_a_plain_setting_name_or_path_is_left_out(message):
    sentence = refusal_sentence(message)
    name = message.split(": ", 1)[1]

    assert name not in sentence
    assert "{name}" not in sentence and "  " not in sentence
    assert sentence.endswith(".")


def test_every_code_is_classified_once():
    user = {_code_of(message) for message, _ in USER_CODES}
    platform = {_code_of(message) for message in PLATFORM_CODES}

    assert not user & platform
    assert user <= harness_refusals.known_codes()
    assert platform <= harness_refusals.known_codes()
    assert harness_refusals.known_codes() == user | platform


def test_a_path_with_brackets_is_shown_whole():
    # The bracketed-hint split applies only to setting names, never relative paths.
    sentence = refusal_sentence("duplicate source path: docs/Report (1).md")

    assert "docs/Report (1).md" in sentence


def test_whether_a_message_is_our_side_is_known():
    assert harness_refusals.is_our_side("github_commit_sha_required") is True
    assert harness_refusals.is_our_side("hosted_isolation_must_be_dedicated_vm") is True
    assert harness_refusals.is_our_side("environment_name_invalid: A") is False
    assert harness_refusals.is_our_side("a_code_the_kit_adds_later") is False


@pytest.mark.parametrize(
    ("message", "expected_code"),
    [
        (
            "hosted_isolation_must_be_dedicated_vm",
            "hosted_isolation_must_be_dedicated_vm",
        ),
        (
            "source_path is outside allowed roots",
            "source_path_outside_allowed_roots",
        ),
        ("new_sandbox_config_code", "new_sandbox_config_code"),
        ("new_sandbox_config_code: SOME_DETAIL", "new_sandbox_config_code"),
        ("Unexpected sandbox failure: sk-live-pasted-here", "sandbox_configuration"),
        ("", "sandbox_configuration"),
    ],
    ids=[
        "known-platform-code",
        "known-platform-phrase",
        "unknown-slug",
        "unknown-slug-with-detail",
        "free-form-prose",
        "empty-message",
    ],
)
def test_configuration_refusal_sentence_always_logs_error_and_stays_our_side(
    message, expected_code, logged
):
    sentence = configuration_refusal_sentence(message)

    assert sentence == our_side_sentence(expected_code)
    assert "Try again" not in sentence and "try again" not in sentence
    assert "sk-live" not in sentence and "SOME_DETAIL" not in sentence
    assert "sk-live" not in repr(logged) and "SOME_DETAIL" not in repr(logged)
    assert logged == [
        (
            "error",
            "harness_sandbox_refusal_on_our_side",
            {
                "code": expected_code,
                "message_len": len(message),
                "message_sha256": _short_sha256(message),
            },
        )
    ]


def test_refusal_sentence_logs_status_code_and_path_and_handles_surrogates(logged):
    platform_msg = "github_commit_sha_required"
    unknown_msg = "unexpected-\ud800-prose"

    refusal_sentence(platform_msg, status_code=400, path="/v1/jobs")
    refusal_sentence(unknown_msg, status_code=422, path="/v1/jobs")

    assert logged == [
        (
            "error",
            "harness_sandbox_refusal_on_our_side",
            {
                "code": "github_commit_sha_required",
                "status_code": 400,
                "path": "/v1/jobs",
                "message_len": len(platform_msg),
                "message_sha256": _short_sha256(platform_msg),
            },
        ),
        (
            "warning",
            "harness_sandbox_refusal_unknown",
            {
                "code": None,
                "status_code": 422,
                "path": "/v1/jobs",
                "message_len": len(unknown_msg),
                "message_sha256": hashlib.sha256(
                    unknown_msg.encode("utf-8", errors="replace")
                ).hexdigest()[:12],
            },
        ),
    ]
