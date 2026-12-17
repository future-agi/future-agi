import hashlib
import io
import json
import tarfile
import uuid
from typing import Any
from uuid import UUID

import structlog
from django.db import DatabaseError
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models.agent_setup import AgentVersionSetup
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import ensure_bucket, get_storage_client

logger = structlog.get_logger(__name__)

_STORAGE_ERRORS = (S3Error, HTTPError)
CONTRACT_MAX_BYTES = 5 * 1_048_576
_CONTRACT_MAX_BYTES = CONTRACT_MAX_BYTES
SEED_MAX_BYTES = CONTRACT_MAX_BYTES
_READING_INPUTS_KEY = "reading_inputs"


def contract_object_key(
    organization_id: UUID, agent_definition_id: UUID, agent_version_id: UUID
) -> str:
    return (
        f"agent-contracts/{organization_id}/{agent_definition_id}/"
        f"{agent_version_id}/{uuid.uuid4()}.json"
    )


def store_version_contract(
    *,
    organization_id: UUID,
    agent_version_id: UUID,
    contract: dict[str, Any],
    replace: bool = False,
) -> bool:
    """Keep the raw contract a version was read into, beside its stored agent.

    Written once, like the agent: a version that already has one, or whose agent
    is not stored yet, is left alone, unless ``replace`` says a build seeded from
    the reading brings the contract it finished with. A phone or LiveKit version
    has nothing to read, so its configured agent is stored first. Returns whether
    this call stored it.
    """
    from simulate.services.configured_agent import ensure_configured_document

    if not contract:
        return False
    body = contract_bytes(contract)
    if len(body) > _CONTRACT_MAX_BYTES:
        logger.warning(
            "agent_contract_too_large",
            agent_version_id=str(agent_version_id),
            size_bytes=len(body),
            max_bytes=_CONTRACT_MAX_BYTES,
        )
        return False
    ensure_configured_document(agent_version_id)
    rows = AgentVersionSetup.no_workspace_objects.filter(
        agent_version_id=agent_version_id
    )
    if not replace:
        rows = rows.filter(contract_object_key="")
    current = rows.values_list(
        "agent_version__agent_definition_id", "contract_object_key"
    ).first()
    if current is None:
        logger.info(
            "agent_contract_skipped",
            agent_version_id=str(agent_version_id),
            reason=(
                "already_stored"
                if AgentVersionSetup.no_workspace_objects.filter(
                    agent_version_id=agent_version_id
                ).exists()
                else "no_stored_agent"
            ),
        )
        return False
    agent_definition_id, previous_key = current
    key = contract_object_key(organization_id, agent_definition_id, agent_version_id)
    client = get_storage_client()
    try:
        ensure_bucket(client, UPLOAD_BUCKET_NAME)
        client.put_object(
            bucket_name=UPLOAD_BUCKET_NAME,
            object_name=key,
            data=io.BytesIO(body),
            length=len(body),
            content_type="application/json",
        )
    except _STORAGE_ERRORS:
        logger.warning(
            "agent_contract_not_stored",
            agent_version_id=str(agent_version_id),
            exc_info=True,
        )
        return False
    stored = AgentVersionSetup.no_workspace_objects.filter(
        agent_version_id=agent_version_id, contract_object_key=previous_key
    ).update(contract_object_key=key)
    if not stored:
        _remove_object(client, key)
    elif previous_key:
        _remove_object(client, previous_key)
    logger.info(
        "agent_contract_stored",
        agent_version_id=str(agent_version_id),
        size_bytes=len(body),
        stored=bool(stored),
        replaced=bool(stored and previous_key),
    )
    return bool(stored)


def contract_bytes(contract: dict[str, Any]) -> bytes:
    """A contract as stored and as handed back to a build: UTF-8, not escaped, so a
    reading's bytes do not grow past the size a build may be handed."""
    return json.dumps(contract, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def version_contract_key(agent_version_id: UUID) -> str:
    """The object key of the contract stored for a version, or "" when it has none.
    A new contract is always written under a new key, so a changed key is a changed contract."""
    return (
        AgentVersionSetup.no_workspace_objects.filter(agent_version_id=agent_version_id)
        .values_list("contract_object_key", flat=True)
        .first()
        or ""
    )


def read_contract(key: str) -> dict[str, Any] | None:
    """The contract stored under ``key``, or None when it cannot be read."""
    if not key:
        return None
    response = None
    try:
        response = get_storage_client().get_object(UPLOAD_BUCKET_NAME, key)
        body: bytes = response.read(_CONTRACT_MAX_BYTES + 1)
        if len(body) > _CONTRACT_MAX_BYTES:
            logger.warning(
                "agent_contract_too_large",
                object_key=key,
                max_bytes=_CONTRACT_MAX_BYTES,
            )
            return None
        contract = json.loads(body)
    except _STORAGE_ERRORS:
        logger.warning("agent_contract_unreadable", object_key=key, exc_info=True)
        return None
    except ValueError:
        logger.warning("agent_contract_invalid", object_key=key)
        return None
    finally:
        if response is not None:
            response.close()
            response.release_conn()
    return contract if isinstance(contract, dict) else None


def stored_version_contract(agent_version_id: UUID) -> dict[str, Any] | None:
    """The raw contract stored for a version, or None when it has none."""
    return read_contract(version_contract_key(agent_version_id))


def has_reading_record(contract: dict[str, Any] | None) -> bool:
    """Whether a contract carries the record of what its reading was made from."""
    return isinstance((contract or {}).get(_READING_INPUTS_KEY), dict)


def has_tool_reading(contract: dict[str, Any] | None) -> bool:
    """A completed reading may omit tools when the agent has none."""
    return isinstance(contract, dict) and (
        isinstance(contract.get("tools"), list)
        or (has_reading_record(contract) and contract.get("tools") is None)
    )


def reading_digest(contract: dict[str, Any] | None) -> str:
    record = (contract or {}).get(_READING_INPUTS_KEY)
    if not isinstance(record, dict):
        return ""
    return hashlib.sha256(contract_bytes(record)).hexdigest()


def stored_read_contract(agent_version_id: UUID) -> dict[str, Any] | None:
    """The contract a version's reading left, or None when it has none or the one it
    has was stored without the reading's record, which a build cannot be seeded from."""
    contract = stored_version_contract(agent_version_id)
    return contract if has_reading_record(contract) else None


def store_environment_contract(
    *, organization_id: UUID, environment_id: UUID, contract: dict[str, Any]
) -> str | None:
    """Keep the contract one environment was approved with, apart from its agent
    version's, and return its key; None when it could not be stored."""
    key = (
        f"environment-contracts/{organization_id}/{environment_id}/{uuid.uuid4()}.json"
    )
    body = contract_bytes(contract)
    if len(body) > _CONTRACT_MAX_BYTES:
        logger.warning(
            "environment_contract_too_large",
            environment_id=str(environment_id),
            size_bytes=len(body),
            max_bytes=_CONTRACT_MAX_BYTES,
        )
        return None
    client = get_storage_client()
    try:
        ensure_bucket(client, UPLOAD_BUCKET_NAME)
        client.put_object(
            bucket_name=UPLOAD_BUCKET_NAME,
            object_name=key,
            data=io.BytesIO(body),
            length=len(body),
            content_type="application/json",
        )
    except _STORAGE_ERRORS:
        logger.warning(
            "environment_contract_not_stored",
            environment_id=str(environment_id),
            exc_info=True,
        )
        return None
    return key


def remove_contract(key: str) -> None:
    """Remove a stored contract nothing points at any more."""
    _remove_object(get_storage_client(), key)


def _remove_object(client, key: str) -> None:
    try:
        client.remove_object(UPLOAD_BUCKET_NAME, key)
    except _STORAGE_ERRORS:
        logger.warning("agent_contract_orphan_left", object_key=key, exc_info=True)


def seeded_from_reading(job) -> bool:
    """Whether the build started from its version's stored reading, so what it
    finished with may stand in for that reading."""
    return bool(((job.payload or {}).get("metadata") or {}).get("seeded_contract"))


def seed_was_used(contract: dict[str, Any] | None) -> bool:
    """Whether a build's contract is the seed it was handed: the seed's bytes carry
    the record of what the reading was made from, and a contract read again has none."""
    return isinstance((contract or {}).get(_READING_INPUTS_KEY), dict)


def approved_design_ignored(job, contract: dict[str, Any] | None) -> bool:
    from simulate.services.harness_design_review import approved_seed_key

    return (
        bool(approved_seed_key(job))
        and seeded_from_reading(job)
        and not seed_was_used(contract)
    )


def approved_with_changes(job) -> bool:
    """Whether the build seeds from a design someone changed before approving, so its
    contract belongs to that environment and not to the agent version."""
    from simulate.services.harness_design_review import approved_contract_key

    return bool(approved_contract_key(job))


def store_build_contract(
    job, *, agent_version_id: UUID | None = None, archive: bytes | None = None
) -> bool:
    """Keep a build's contract on the version the build stored its agent on.

    The build's authoring archive and its agent arrive in either order; whichever
    comes second stores the contract, since it needs both. A build that used the
    version's reading as its seed replaces the reading's contract with its own; one
    that read the agent again keeps the reading's, which later builds seed from.
    """
    from simulate.services.hosted_harness_gateway import authored_contract

    if agent_version_id is None:
        from simulate.services.hosted_harness import frozen_build_pin

        pinned = frozen_build_pin(job)
        agent_version_id = pinned.id if pinned else job.agent_version_id
    if agent_version_id is None:
        return False
    if archive is None:
        archive = _frozen_authoring_archive(job)
    if archive is None:
        return False
    contract = authored_contract(archive)
    try:
        return store_version_contract(
            organization_id=job.organization_id,
            agent_version_id=agent_version_id,
            contract=contract,
            replace=seeded_from_reading(job)
            and seed_was_used(contract)
            and not approved_with_changes(job),
        )
    except DatabaseError:
        logger.warning(
            "agent_contract_not_stored",
            job_id=str(job.id),
            agent_version_id=str(agent_version_id),
            exc_info=True,
        )
        return False


def store_environment_version_contract(environment_version_id: UUID) -> bool:
    """Keep the contract a rebuilt environment version carries on the agent version
    it was built for, so a version made outside a build (a provider Sync, a prompt
    edit) gets the contract its first build wrote. Written once, like any other."""
    from simulate.models import HarnessEnvironmentVersion
    from simulate.services.harness_versioning.archives import (
        get_archive,
        read_members,
    )

    environment_version = (
        HarnessEnvironmentVersion.no_workspace_objects.filter(id=environment_version_id)
        .values("organization_id", "agent_version_id", "archive_object_key")
        .first()
    )
    if (
        environment_version is None
        or not environment_version["agent_version_id"]
        or not environment_version["archive_object_key"]
    ):
        return False
    try:
        body = get_archive(environment_version["archive_object_key"])
        members = read_members(body, {"contract.json"}, _CONTRACT_MAX_BYTES)
        contract = json.loads(members["contract.json"])
    except (*_STORAGE_ERRORS, tarfile.TarError, KeyError, ValueError) as error:
        logger.warning(
            "environment_contract_unreadable",
            environment_version_id=str(environment_version_id),
            error=type(error).__name__,
        )
        return False
    if not isinstance(contract, dict):
        return False
    try:
        return store_version_contract(
            organization_id=environment_version["organization_id"],
            agent_version_id=environment_version["agent_version_id"],
            contract=contract,
        )
    except DatabaseError:
        logger.warning(
            "agent_contract_not_stored",
            environment_version_id=str(environment_version_id),
            exc_info=True,
        )
        return False


def _frozen_authoring_archive(job) -> bytes | None:
    from simulate.services.harness_versioning.archives import own_authoring_key

    key = own_authoring_key(job)
    if not key:
        return None
    response = None
    try:
        response = get_storage_client().get_object(UPLOAD_BUCKET_NAME, key)
        return response.read()
    except _STORAGE_ERRORS:
        logger.warning(
            "authoring_archive_unreadable", job_id=str(job.id), exc_info=True
        )
        return None
    finally:
        if response is not None:
            response.close()
            response.release_conn()
