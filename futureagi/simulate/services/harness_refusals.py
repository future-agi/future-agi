"""User-facing sentences for ALK sandbox refusals on the connect path.

The kit answers with a code (``github_ref_invalid``), a code and the name it is about
(``environment_value_contains_nul: API_URL``), or a short phrase (``uploaded source was
not found``). The platform owns every sentence a user reads:

- a refusal the user can fix says what failed, naming the field by its label in the UI,
  then the one thing to do;
- a refusal only the platform's own request or sandbox deployment can cause shares one
  sentence that keeps the code for support, and is logged as an error;
- any other code gets a generic sentence and its code. The kit's own message never
  reaches the page or server logs, because it can repeat what was typed; only the
  validated code plus message length and hash go to the server log.

A name the refusal carries is shown only when it passes the check for a setting name or
a relative path, and is short, so a secret pasted where a name belongs is not echoed.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_SETTING = "setting"
_PATH = "path"
_SETTING_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_PATH_PART = re.compile(r"[A-Za-z0-9._@+() -]{1,128}")
_PATH_MAX = 200

# A refusal the user can fix: (sentence, kind of name it carries or None). ``{name}``
# expands to " <name>" when the name passes its check, and to "" otherwise.
_USER: dict[str, tuple[str, str | None]] = {
    "github_repository_invalid": (
        "The Repository link isn't a GitHub repository we can read. Enter it as "
        "https://github.com/owner/repository.",
        None,
    ),
    "github_repository_url_must_point_to_repository_or_branch": (
        "The Repository link points at a file or commit inside the repository. Use the "
        "repository's link, or its .../tree/branch link.",
        None,
    ),
    "github_ref_invalid": (
        "The branch in the Repository link isn't a valid branch name. Copy the branch's "
        "link from GitHub and paste it again.",
        None,
    ),
    "source may contain at most 5000 files": (
        "The uploaded folder has more than 5000 files. Upload only the agent's folder, "
        "without dependencies or build output.",
        None,
    ),
    "source exceeds the 50 MiB file or 200 MiB bundle limit": (
        "The uploaded folder is too large: a file is over 50 MiB or the folder is over "
        "200 MiB. Leave out large data, dependencies and build output, and upload again.",
        None,
    ),
    "duplicate source path": (
        "Two files in the uploaded folder have the same path{name}. Remove one and "
        "upload the folder again.",
        _PATH,
    ),
    "unsafe source path": (
        "A file in the uploaded folder{name} points outside the folder. Upload the "
        "folder again without it.",
        _PATH,
    ),
    "may contain secrets": (
        "The uploaded file{name} may hold secrets. Leave it out of the folder and add "
        "its values under Environment variables instead.",
        _PATH,
    ),
    "uploaded source was not found": (
        "The uploaded folder is no longer available. Upload the folder again.",
        None,
    ),
    "uploaded source is incomplete": (
        "The folder upload didn't finish. Upload the folder again.",
        None,
    ),
    "environment_values_limit_exceeded": (
        "There are too many Environment variables. Remove the ones the agent doesn't "
        "read.",
        None,
    ),
    "environment_values_size_exceeded": (
        "The Environment variables are too large together. Shorten or remove the "
        "largest ones, and use Upload credential file for a credential file.",
        None,
    ),
    "environment_value_conflicts_with_secret_reference": (
        "The same name is set both in Environment variables and as a credential. Keep "
        "it in one place.",
        None,
    ),
    "environment_name_invalid": (
        "The environment variable name{name} isn't valid. Use letters, digits and "
        "underscores, starting with a letter or underscore.",
        _SETTING,
    ),
    "environment_name is invalid": (
        "The environment variable name isn't valid. Use letters, digits and underscores, "
        "starting with a letter or underscore.",
        None,
    ),
    "environment_name_reserved": (
        "The environment variable name{name} is used by the runner itself. Send the "
        "value under another name and read that name in the agent.",
        _SETTING,
    ),
    "environment_name is reserved": (
        "That environment variable name is used by the runner itself. Choose another "
        "name and read that name in the agent.",
        None,
    ),
    # Non-secret environment variable rows go to connector config, which also rejects runner-reserved names.
    "connector_config_name_reserved": (
        "The environment variable name{name} is used by the runner itself. Send the "
        "value under another name and read that name in the agent.",
        _SETTING,
    ),
    "environment_value_contains_nul": (
        "The environment variable{name} contains a null character. Remove it and save "
        "again.",
        _SETTING,
    ),
    "secret_reference_name_invalid": (
        "The credential name{name} isn't valid. Use letters, digits and underscores, "
        "starting with a letter or underscore.",
        _SETTING,
    ),
    "secret_alias_reserved": (
        "The credential name{name} is used by the runner itself. Store the credential "
        "under another name and read that name in the agent.",
        _SETTING,
    ),
    "sandbox_secret_reference_refused": (
        "The credential{name} can't be used in the cloud check. Enter its value again "
        "or upload it with Upload credential file.",
        _SETTING,
    ),
    "secret_file_reference_unavailable_or_consumed": (
        "The uploaded credential file was already used or has expired. Use Upload "
        "credential file to upload it again.",
        None,
    ),
    "credential file may not exceed 5 MiB": (
        "The credential file is over 5 MiB. Upload the credential file itself, not a "
        "folder or archive.",
        None,
    ),
    "credential file is empty": (
        "The credential file is empty. Upload the file that holds the credentials.",
        None,
    ),
    "Google application credentials must be a valid JSON object": (
        "The Google credentials file isn't a JSON key file. Upload the service account "
        "key you downloaded from Google Cloud.",
        None,
    ),
}

# Refusals only the platform's own request or sandbox deployment can cause.
_PLATFORM = frozenset(
    {
        "exactly_one_source_required",
        "provider_only_requires_connect_only_provider",
        "A subfolder needs a GitHub repository to read it from.",
        "subfolder_requires_github_source",
        "A subfolder needs the generic harness, which this job didn't ask for.",
        "github_ref_conflicts_with_repository_url",
        "github_commit_sha_required",
        "github_commit_sha_invalid",
        "source_locator_missing",
        "one relative path is required per file",
        "source_id is invalid",
        "secret_file_reference_invalid",
        "provider_phone_requires_connect_only_voice",
        "phone_dialer_config_is_platform_owned",
        "retell_chat_environment_backed_not_supported",
        "environment_backed_requires_vapi_or_retell",
        "environment_backed_target_is_provision_output",
        "provider_lifecycle_manifest_must_be_source_relative",
        "provider_import_requires_vapi_or_retell",
        "provider_mode_only_supported_for_vapi_retell_or_phone_connect_only",
        "retry_domain_unsafe",
        "retry_backoff_invalid",
        "target_model_must_be_nonempty_string",
        "public_material_admission_local_operator_required",
        "harness_job_version_unsupported",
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
        "hosted_secret_manager_unsupported",
        "hosted_secret_purpose_invalid",
        "hosted_privileged_execution_forbidden",
        "hosted_runtime_control_forbidden",
        "hosted_source_must_be_read_only",
        "resolved_secret_forbidden",
        "source_path must be an existing directory",
        "source_path is outside allowed roots",
        "sandbox_token_not_configured",
        "sandbox_vault_reference_unknown",
    }
)

# Map phrase-shaped our-side refusals to slugs so raw kit prose never appears in brackets.
_PLATFORM_SLUGS = {
    "A subfolder needs a GitHub repository to read it from.": (
        "subfolder_needs_github_repository"
    ),
    "A subfolder needs the generic harness, which this job didn't ask for.": (
        "subfolder_needs_generic_harness"
    ),
    "one relative path is required per file": "source_path_per_file_required",
    "source_id is invalid": "source_id_invalid",
    "source_path must be an existing directory": "source_path_not_a_directory",
    "source_path is outside allowed roots": "source_path_outside_allowed_roots",
}

_PLATFORM_SENTENCE = (
    "We couldn't start the check because of a problem on our side ({code}). "
    "Trying again won't help until we fix it; contact support."
)
_UNKNOWN_SENTENCE = (
    "The agent sandbox refused this{code}. Check the agent source and its settings, "
    "then try again; if it keeps happening, contact support."
)

# The one refusal whose path precedes the phrase: "{path} may contain secrets; ...".
_SECRET_FILE_SUFFIX = " may contain secrets; upload it through the .env control"
_CODE = re.compile(r"[a-z][a-z0-9_]{0,99}")


def known_codes() -> frozenset[str]:
    """Every code this module has its own sentence for."""
    return frozenset(_USER) | _PLATFORM


def _split(message: str) -> tuple[str, str | None]:
    """The code a refusal names, and the name it is about, if it carries one."""
    if message.endswith(_SECRET_FILE_SUFFIX):
        return "may contain secrets", message.removesuffix(_SECRET_FILE_SUFFIX)
    if message in _USER or message in _PLATFORM:
        return message, None
    code, separator, rest = message.partition(": ")
    if not separator:
        return message, None
    return code, rest.strip()


def _shown_name(name: str | None, kind: str | None) -> str | None:
    """The name as the page may show it, or None when it isn't plainly a name."""
    if not name or kind is None:
        return None
    if kind == _SETTING:
        # Strip the kit's bracketed hint after a reserved setting name; paths keep brackets.
        name = name.split(" (", 1)[0].strip()
        return name if _SETTING_NAME.fullmatch(name) else None
    path = PurePosixPath(name)
    if (
        len(name) > _PATH_MAX
        or path.is_absolute()
        or not path.parts
        or any(part == ".." or not _PATH_PART.fullmatch(part) for part in path.parts)
    ):
        return None
    return name


def short_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def _log_fields(
    message: str,
    *,
    code: str | None,
    status_code: int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {"code": code}
    if status_code is not None:
        fields["status_code"] = status_code
    if path is not None:
        fields["path"] = path
    fields["message_len"] = len(message)
    fields["message_sha256"] = short_sha256(message)
    return fields


def our_side_sentence(code: str) -> str:
    """The shared our-side sentence for a fault of the platform's own, logged by its caller."""
    return _PLATFORM_SENTENCE.format(code=code)


def unknown_refusal_sentence() -> str:
    """The generic refusal sentence without a code, when the caller logs diagnostics."""
    return _UNKNOWN_SENTENCE.format(code="")


def is_our_side(message: str) -> bool:
    """Whether a refusal message is one only the platform's own request can cause."""
    return _split(message)[0] in _PLATFORM


def configuration_refusal_sentence(
    message: str,
    *,
    status_code: int | None = None,
    path: str | None = None,
) -> str:
    """The our-side sentence for a sandbox configuration refusal."""
    code, _ = _split(message)
    if code in _PLATFORM:
        shown = _PLATFORM_SLUGS.get(code, code)
    elif _CODE.fullmatch(code):
        shown = code
    else:
        shown = "sandbox_configuration"
    logger.error(
        "harness_sandbox_refusal_on_our_side",
        **_log_fields(message, code=shown, status_code=status_code, path=path),
    )
    return our_side_sentence(shown)


def refusal_sentence(
    message: str,
    *,
    status_code: int | None = None,
    path: str | None = None,
) -> str:
    """The sentence the page shows for one refusal message from the sandbox."""
    code, name = _split(message)
    if code in _USER:
        template, kind = _USER[code]
        shown = _shown_name(name, kind)
        return template.format(name=f" {shown}" if shown else "")
    if code in _PLATFORM:
        shown = _PLATFORM_SLUGS.get(code, code)
        logger.error(
            "harness_sandbox_refusal_on_our_side",
            **_log_fields(message, code=shown, status_code=status_code, path=path),
        )
        return _PLATFORM_SENTENCE.format(code=shown)
    shown_code = code if _CODE.fullmatch(code) else None
    logger.warning(
        "harness_sandbox_refusal_unknown",
        **_log_fields(message, code=shown_code, status_code=status_code, path=path),
    )
    return _UNKNOWN_SENTENCE.format(code=f" ({shown_code})" if shown_code else "")
