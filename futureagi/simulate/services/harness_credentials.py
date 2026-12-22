from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from django.core.files.uploadedfile import SimpleUploadedFile

from agentcc.services.credential_manager import reject_encrypted_prefix
from simulate.models import (
    HarnessCredentialFile,
    HarnessEnvironmentCredentials,
    HostedHarnessSecret,
)

PLATFORM_FILE_MANAGER = "harness_environment_file"
# A hosted credential file crosses as an encrypted JSON secret, so its ref is
# indistinguishable from a value ref except by this key prefix.
HOSTED_FILE_KEY_PREFIX = "harness-google-adc-"
# A file staged in a workspace carries that workspace in its key, after this marker.
_STAGED_WORKSPACE_MARKER = "w"
# Passed where no workspace check applies (a caller that has no workspace context).
ANY_WORKSPACE: Any = object()
# A names-only ref to a value in the pinned agent version's credential set.
AGENT_VERSION_KEY_PREFIX = "harness-agent-version:"
# The names-only ref of the one file a hosted agent version holds: Google ADC JSON.
AGENT_VERSION_FILE_KEY = (
    f"{AGENT_VERSION_KEY_PREFIX}GOOGLE_APPLICATION_CREDENTIALS_JSON"
)


def staged_file_key(workspace) -> str:
    """A new key for a hosted credential file staged in ``workspace``."""
    if workspace is None:
        return f"{HOSTED_FILE_KEY_PREFIX}{uuid.uuid4().hex}"
    return (
        f"{HOSTED_FILE_KEY_PREFIX}{_STAGED_WORKSPACE_MARKER}"
        f"{uuid.UUID(str(workspace.pk)).hex}-{uuid.uuid4().hex}"
    )


def _staged_file_workspace(key: str) -> str | None:
    """The workspace (hex id) a staged file's key names, or None for a key that names
    none (staged without a workspace, or before keys carried one)."""
    if not key.startswith(HOSTED_FILE_KEY_PREFIX):
        return None
    rest = key[len(HOSTED_FILE_KEY_PREFIX) :]
    if not rest.startswith(_STAGED_WORKSPACE_MARKER):
        return None
    workspace_hex, _, _ = rest[len(_STAGED_WORKSPACE_MARKER) :].partition("-")
    return workspace_hex


def staged_file_in_workspace(reference, workspace) -> bool:
    """Whether a staged file's ref may be used in ``workspace``: a file staged in a
    workspace is usable only there."""
    if workspace is ANY_WORKSPACE:
        return True
    staged_in = _staged_file_workspace(str(reference.get("key") or ""))
    if staged_in is None:
        return True
    return workspace is not None and uuid.UUID(str(workspace.pk)).hex == staged_in


def agent_version_secret_ref(
    name: str, *, purpose: str = "target_provider"
) -> dict[str, str]:
    """A names-only ref the resolver answers from the pinned version's set."""
    if purpose not in ALLOWED_MINT_SECRET_PURPOSES:
        raise ValueError(
            f"unsupported secret purpose {purpose!r}; expected one of "
            f"{', '.join(sorted(ALLOWED_MINT_SECRET_PURPOSES))}"
        )
    return {
        "manager": "platform-vault",
        "key": f"{AGENT_VERSION_KEY_PREFIX}{name}",
        "version": "1",
        "purpose": purpose,
    }


def infer_credential_purpose(alias: str, data: Mapping[str, Any] | None) -> str:
    """Infer the secret purpose for an inline ``credential_values`` alias from job payload fields.

    - ``source.website.auth_secret_alias`` (when ``source.kind == "website"``) -> ``target_site_login``
    - ``metadata.remote_browser.credential_alias`` or ``metadata.surface.remote_browser.credential_alias``
      -> ``browser_provider``
    - All other aliases -> ``target_provider``

    If the same alias is claimed by both website login and remote browser provider,
    falls back to ``target_provider`` so downstream purpose validation rejects the conflict.
    """
    if not isinstance(data, Mapping) or not alias:
        return "target_provider"
    is_site_login = False
    source = data.get("source")
    if isinstance(source, Mapping) and source.get("kind") == "website":
        website = source.get("website")
        if (
            isinstance(website, Mapping)
            and str(website.get("auth_secret_alias") or "").strip() == alias
        ):
            is_site_login = True
    is_browser_provider = False
    metadata = data.get("metadata")
    if isinstance(metadata, Mapping):
        candidates: list[Any] = [metadata.get("remote_browser")]
        surface = metadata.get("surface")
        if isinstance(surface, Mapping):
            candidates.append(surface.get("remote_browser"))
        for candidate in candidates:
            if (
                isinstance(candidate, Mapping)
                and str(candidate.get("credential_alias") or "").strip() == alias
            ):
                is_browser_provider = True
                break
    if is_site_login and is_browser_provider:
        return "target_provider"
    if is_site_login:
        return "target_site_login"
    if is_browser_provider:
        return "browser_provider"
    return "target_provider"


ALLOWED_MINT_SECRET_PURPOSES = frozenset(
    {"target_provider", "browser_provider", "target_site_login"}
)


def mint_secret_refs(
    organization,
    secret_values,
    created: list | None = None,
    *,
    purpose: str = "target_provider",
) -> dict[str, dict[str, str]]:
    """Store each value as an organization secret and return its opaque ref.

    ``created`` receives each stored key as soon as its row exists, so a caller can
    remove what was stored even if a later value fails."""
    if purpose not in ALLOWED_MINT_SECRET_PURPOSES:
        raise ValueError(
            f"unsupported secret purpose {purpose!r}; expected one of "
            f"{', '.join(sorted(ALLOWED_MINT_SECRET_PURPOSES))}"
        )
    for secret_value in secret_values.values():
        reject_encrypted_prefix(secret_value)
    refs = {}
    for alias, secret_value in secret_values.items():
        key = f"harness-{alias.lower()}-{uuid.uuid4().hex}"
        HostedHarnessSecret.objects.create(
            organization=organization,
            name=key,
            version="1",
            encrypted_value=secret_value,
        )
        if created is not None:
            created.append(key)
        refs[alias] = {
            "manager": "platform-vault",
            "key": key,
            "version": "1",
            "purpose": purpose,
        }
    return refs


def is_names_only_ref(ref: Any) -> bool:
    """Whether this ref names a value in the pinned agent version's set."""
    return str(ref.get("key") or "").startswith(AGENT_VERSION_KEY_PREFIX)


def is_credential_file_ref(ref) -> bool:
    """Whether this ref addresses an uploaded file rather than a typed value."""
    if not isinstance(ref, dict):
        return False
    if ref.get("manager") == PLATFORM_FILE_MANAGER:
        return True
    key = str(ref.get("key") or "")
    return key.startswith(HOSTED_FILE_KEY_PREFIX) or key == AGENT_VERSION_FILE_KEY


def request_scope(request) -> tuple[Any, Any]:
    """The request's organization and workspace, the workspace resolved as every job
    read resolves it (``X-Workspace-Id`` when nothing set ``request.workspace``)."""
    from simulate.services.harness_provider import request_workspace

    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    return organization, request_workspace(request)


def store_credential_file(uploaded, environment_name: str, *, organization, workspace):
    content = uploaded.read()
    record = HarnessCredentialFile(
        organization=organization,
        workspace=workspace,
        environment_name=environment_name,
        filename=str(getattr(uploaded, "name", None) or "credential")[:255],
        content_type=str(
            getattr(uploaded, "content_type", None) or "application/octet-stream"
        )[:255],
        size=len(content),
    )
    record.set_content(content)
    record.save()
    return record


def credential_file_ref(record: HarnessCredentialFile) -> dict[str, str]:
    return {
        "manager": PLATFORM_FILE_MANAGER,
        "key": str(record.id),
        "version": str(record.updated_at.timestamp()),
        "purpose": "target_provider",
    }


def _platform_file_ids(secret_refs: dict[str, dict[str, Any]]) -> list[str]:
    return [
        str(ref.get("key"))
        for ref in secret_refs.values()
        if ref.get("manager") == PLATFORM_FILE_MANAGER and ref.get("key")
    ]


def materialize_secret_refs(
    secret_refs: dict[str, dict[str, Any]],
    *,
    organization,
    client,
    workspace=None,
) -> dict[str, dict[str, Any]]:
    """Replace durable platform file refs with fresh attempt-scoped runner refs."""

    materialized: dict[str, dict[str, Any]] = {}
    for alias, ref in secret_refs.items():
        if ref.get("manager") != PLATFORM_FILE_MANAGER:
            materialized[alias] = ref
            continue
        record = HarnessCredentialFile.objects.get(
            id=ref["key"], organization=organization, deleted=False
        )
        if (
            workspace is not None
            and record.workspace_id is not None
            and record.workspace_id != workspace.id
        ):
            raise HarnessCredentialFile.DoesNotExist(
                "credential file belongs to another workspace"
            )
        uploaded = SimpleUploadedFile(
            record.filename,
            record.get_content(),
            content_type=record.content_type,
        )
        response = client.upload_secret_file(uploaded, record.environment_name)
        materialized[alias] = response["secret_ref"]
    return materialized


def save_environment_credentials(
    harness_job_id: str,
    *,
    environment_values: dict[str, str],
    secret_refs: dict[str, dict[str, Any]],
    organization,
    workspace,
) -> HarnessEnvironmentCredentials:
    profile, _ = HarnessEnvironmentCredentials.objects.get_or_create(
        harness_job_id=harness_job_id,
        defaults={"organization": organization, "workspace": workspace},
    )
    if profile.organization_id != organization.id:
        raise PermissionError("harness environment belongs to another organization")
    profile.workspace = workspace
    profile.set_environment(environment_values)
    profile.credential_file_ids = _platform_file_ids(secret_refs)
    profile.save()
    return profile


def credentials_for_rerun(
    harness_job_id: str,
    *,
    organization,
    client,
    environment_overrides: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    profile = HarnessEnvironmentCredentials.objects.get(
        harness_job_id=harness_job_id,
        organization=organization,
        deleted=False,
    )
    environment = profile.get_environment()
    environment.update(environment_overrides or {})
    durable_refs = {}
    for file_id in profile.credential_file_ids:
        record = HarnessCredentialFile.objects.get(
            id=file_id, organization=organization, deleted=False
        )
        durable_refs[record.environment_name] = credential_file_ref(record)
    refs = materialize_secret_refs(
        durable_refs, organization=organization, client=client
    )
    if environment_overrides:
        profile.set_environment(environment)
        profile.save(update_fields=["encrypted_environment", "updated_at"])
    return environment, refs


_CREDENTIAL_FILE_PREFIX = "futureagi.credential-file.v1:"


def encode_credential_file(alias: str, secret_content: bytes) -> str:
    """Envelope carried only inside encrypted credentials and private guest uploads."""
    import base64
    import json

    return _CREDENTIAL_FILE_PREFIX + json.dumps(
        {"name": alias, "content": base64.b64encode(secret_content).decode("ascii")},
        separators=(",", ":"),
    )


def decode_credential_file(secret_value: str) -> tuple[str, bytes] | None:
    """Decode a stored envelope, rejecting aliases the upload boundary disallows."""
    import base64
    import json

    from simulate.credential_validation import is_valid_stored_credential_alias
    from simulate.services.hosted_harness import HostedHarnessError

    if not secret_value.startswith(_CREDENTIAL_FILE_PREFIX):
        return None
    try:
        secret_document = json.loads(secret_value[len(_CREDENTIAL_FILE_PREFIX) :])
        alias = secret_document["name"]
        if not is_valid_stored_credential_alias(alias):
            raise ValueError
        secret_content = base64.b64decode(secret_document["content"], validate=True)
    except (ValueError, KeyError, TypeError):
        raise HostedHarnessError(
            "credential_file_invalid",
            "Stored credential file is invalid",
            status_code=422,
        ) from None
    return alias, secret_content
