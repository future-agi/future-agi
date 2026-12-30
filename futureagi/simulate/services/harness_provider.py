"""Public execution-backend switch for the hosted ALK harness control plane.

``HARNESS_PROVIDER=hosted`` persists jobs and starts the platform-managed gateway.
``HARNESS_PROVIDER=sandbox`` proxies to an out-of-process ALK sandbox server.
The hosted gateway independently selects Daytona or E2B through
``HOSTED_SANDBOX_PROVIDER``; the public v1.6 request contract does not change.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from django.conf import settings
from django.core import signing
from django.core.exceptions import (
    RequestDataTooBig,
    TooManyFieldsSent,
    TooManyFilesSent,
    ValidationError,
)
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.utils import timezone
from minio.error import MinioException
from rest_framework import status
from rest_framework.response import Response
from temporalio.exceptions import TemporalError
from urllib3.exceptions import HTTPError as StorageTransportError

from model_hub.utils.workspace_scope import (
    request_organization as _workspace_request_organization,
)
from simulate.credential_validation import (
    filter_user_environment_names,
    user_env_choices,
)
from simulate.models import (
    AgentDefinition,
    AgentScan,
    HostedHarnessConversation,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
    RunTest,
    TestExecution,
)
from simulate.selectors.agent_environments import in_scope, listed_environment_jobs
from simulate.selectors.run_cost import run_cost_detail
from simulate.selectors.runs import user_runs
from simulate.serializers.agent_reading import clean_entry_options
from simulate.serializers.harness_job import source_entry
from simulate.services.canonical_json import canonical_digest
from simulate.services.connected_agent_config import (
    CONFIGURED_CONNECTORS,
    configured_runtime,
)
from simulate.services.hosted_harness_conversation import serialize_conversation
from simulate.services.prebuild_gate import (
    PREBUILD_MAX_BYTES,
    PREBUILD_MAX_FILES,
    PREBUILD_SKIP_DIRS,
)
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.private_storage import PrivateStorageConfigurationError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from accounts.models import Workspace
    from simulate.models import (
        HarnessAgentVersionRuntime,
        HarnessSourceReview,
        HarnessSuiteVersion,
    )
    from simulate.services.harness_actor_rules import ActorRecord
    from simulate.services.harness_credential_probes import ProbeResult
    from simulate.services.harness_sandbox import HarnessSandboxClient
    from simulate.services.harness_scenario_lifecycle import (
        LifecycleView,
        NegativeControl,
    )
    from simulate.services.harness_scenario_sources import SourceView
    from simulate.services.scenario_faults import FaultProblem, FaultTarget

logger = logging.getLogger(__name__)


class ListLifecycle(TypedDict):
    """The lifecycle the scenarios list reads, on the pair in view: what it filters by, each case's view, the
    archived cases, and how an unsaved case's sources resolve."""

    wanted: str
    suite: HarnessSuiteVersion
    resolve_sources: Callable[[dict[str, list[Any]]], dict[str, list[SourceView]]]
    views: dict[str, LifecycleView]
    archived: list[LifecycleView]
    archived_rows: list[HostedHarnessScenario]
    archived_views: dict[str, LifecycleView]


class UncoveredLevel(TypedDict):
    axis: str
    level: str


class UncoveredLevels(TypedDict):
    uncovered: list[UncoveredLevel]
    coverage_recorded: bool


class AmendReceipt(TypedDict):
    """What became of one scenario's change in an amend."""

    scenario: str
    outcome: str
    why: str
    code: str
    field: str | None
    problems: NotRequired[list[FaultProblem]]


_SOURCE_ARCHIVE_SUFFIXES = (".zip", ".tar", ".tar.gz", ".tgz", ".rar", ".7z")
_SOURCE_ARCHIVE_DETAIL = (
    "upload the expanded project folder; archives are not supported"
)
_MIB = 1024 * 1024
_SOURCE_UPLOAD_MAX_BYTES = PREBUILD_MAX_BYTES
_SOURCE_UPLOAD_MAX_FILES = PREBUILD_MAX_FILES
# Multipart framing and one `paths` field per file, on top of the files themselves.
_SOURCE_UPLOAD_FRAMING_BYTES = 8 * _MIB


def _receive_source_zip(request, store) -> Response:
    from simulate.services.harness_source_zip import unpack_source_zip
    from simulate.services.hosted_harness import HostedHarnessError

    archives = request.FILES.getlist("archive")
    if len(archives) != 1 or "files" in request.FILES or "paths" in request.data:
        return Response(
            build_error_envelope(
                "Choose a single ZIP or a source folder.", status_code=400
            ),
            status=400,
        )
    max_files = max(
        int(getattr(settings, "DATA_UPLOAD_MAX_NUMBER_FILES", 0) or 0),
        _SOURCE_UPLOAD_MAX_FILES,
    )
    try:
        with unpack_source_zip(
            archives[0],
            _SOURCE_UPLOAD_MAX_BYTES,
            max_files,
        ) as source:
            return Response(store(*source), status=status.HTTP_201_CREATED)
    except HostedHarnessError as exc:
        return Response(exc.as_dict(), status=exc.status_code)


def _rejected_archive_upload(files) -> Response | None:
    """Refuse a lone archive: nothing unpacks it, so it would ship as an opaque blob."""
    if len(files) == 1 and str(files[0].name).lower().endswith(
        _SOURCE_ARCHIVE_SUFFIXES
    ):
        return Response(
            {"detail": _SOURCE_ARCHIVE_DETAIL},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def declared_length_over(request, max_bytes: int) -> bool:
    """Whether the request declares a body over `max_bytes`, read before Django reads the body:
    the size of the parsed files is known only after the whole request has been buffered (up to
    `DATA_UPLOAD_MAX_MEMORY_SIZE`)."""
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    return declared > max_bytes


def _format_upload_limit(max_bytes: int) -> str:
    if max_bytes % _MIB == 0:
        return f"{max_bytes // _MIB} MiB"
    return f"{max_bytes:,} bytes"


def _oversized_upload(request) -> Response | None:
    """Refuse on the declared length, before Django reads the body."""
    max_bytes = _SOURCE_UPLOAD_MAX_BYTES + _SOURCE_UPLOAD_FRAMING_BYTES
    if declared_length_over(request, max_bytes):
        limit = _format_upload_limit(max_bytes)
        return Response(
            {"detail": f"source upload request may not exceed {limit}"},
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )
    return None


# The code the frontend matches to name the file-count limit.
_SOURCE_FILE_LIMIT_CODE = "source_file_limit_exceeded"


def _unparsable_upload(request) -> Response | None:
    """Parse the multipart body here, so a request over Django's part limits gets
    the API's JSON error instead of Django's HTML 400."""
    try:
        _ = request.FILES  # parses the whole body, its fields included
    except (TooManyFilesSent, TooManyFieldsSent):
        return Response(
            build_error_envelope(
                f"uploads support at most {settings.DATA_UPLOAD_MAX_NUMBER_FILES} "
                "files; trim the folder to the agent's own source",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=_SOURCE_FILE_LIMIT_CODE,
            ),
            status=status.HTTP_400_BAD_REQUEST,
        )
    except RequestDataTooBig:
        limit = _format_upload_limit(settings.DATA_UPLOAD_MAX_MEMORY_SIZE)
        return Response(
            build_error_envelope(
                f"source upload fields may not exceed {limit}",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            ),
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )
    return None


def _validate_phone_connectivity(payload) -> None:
    """A phone-only target uses platform telephony, never customer SIP credentials."""
    from simulate.services.phone_telephony import (
        E164_PATTERN,
        platform_phone_telephony,
        refuse_disallowed_destination,
        refuse_excessive_dial_calls,
        uses_platform_phone_telephony,
    )

    if not uses_platform_phone_telephony(payload):
        return
    refuse_disallowed_destination(payload)
    refuse_excessive_dial_calls(payload)
    telephony = platform_phone_telephony()
    missing = [name for name, value in telephony.items() if not value]
    if missing:
        from simulate.services.hosted_harness import HostedHarnessError

        raise HostedHarnessError(
            "phone_dialer_not_configured",
            "Platform outbound calling is not configured: " + ", ".join(missing),
            status_code=503,
        )
    if not E164_PATTERN.fullmatch(telephony["SIP_OUTBOUND_FROM_NUMBER"]):
        from simulate.services.hosted_harness import HostedHarnessError

        raise HostedHarnessError(
            "phone_dialer_caller_id_invalid",
            "Platform SIP_OUTBOUND_FROM_NUMBER must be an E.164 caller ID",
            status_code=503,
        )


def _validate_github_installation(
    organization_id: Any, workspace_id: Any, payload: dict[str, Any]
) -> None:
    source = payload.get("source") or {}
    installation_id = str(source.get("installation_id") or "")
    if source.get("kind") != "github" or not installation_id:
        return
    from integrations.services.github_app import installation_connected

    if organization_id is None or not installation_connected(
        organization_id=organization_id,
        workspace_id=workspace_id,
        installation_id=installation_id,
    ):
        from simulate.services.hosted_harness import HostedHarnessError

        raise HostedHarnessError(
            "github_installation_not_connected",
            "Connect GitHub in Settings > Integrations before building from a"
            " private repository",
            status_code=422,
        )


def _replayed_version_id(
    organization: Any,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    workspace: Workspace | None,
    request_digest: str,
) -> Any:
    """The version a same-key replay of a creation naming no version was admitted
    with: the one its job was frozen on, else its pin. A creation naming no agent
    counts only when its job was bound to a connected agent it reused. None for a
    first request, or one that names its version."""
    from simulate.services.harness_agent_versions import CONNECTED_OWNER
    from simulate.services.hosted_harness import find_replayed_job, frozen_build_pin

    metadata = payload.get("metadata") or {}
    if metadata.get("agent_version_id"):
        return None
    replayed = find_replayed_job(
        organization,
        payload,
        idempotency_key=idempotency_key,
        workspace=workspace,
        request_digest=request_digest,
    )
    if replayed is None:
        return None
    bound = (replayed.payload or {}).get("metadata") or {}
    if (
        not metadata.get("agent_definition_id")
        and bound.get("agent_definition_owner") != CONNECTED_OWNER
    ):
        return None
    return getattr(frozen_build_pin(replayed), "id", None) or replayed.agent_version_id


def _replayed_job_runtime(job: Any, payload: dict[str, Any]) -> Any:
    """The stored settings of the version a replayed job was frozen on, applied to
    the request as its first creation applied them, whatever that version's state
    is now. None when the version has none."""
    from simulate.services.harness_agent_versions import _side_row
    from simulate.services.hosted_harness import HostedHarnessError, frozen_build_pin

    version_id = getattr(frozen_build_pin(job), "id", None) or job.agent_version_id
    runtime = _side_row(version_id) if version_id else None
    if runtime is None:
        return None
    try:
        payload["source"] = _connected_build_source(runtime, payload)
    except (HostedHarnessError, ValueError, ValidationError):
        # The version no longer reads as it did when built: the replay still
        # answers with its job, which nothing here changes.
        return None
    return runtime


def _connected_build_runtime(
    organization_id: Any,
    workspace: Workspace | None,
    payload: dict[str, Any],
    *,
    replayed_version_id: Any = None,
) -> Any:
    """The version a creation from an agent connected on the Agents page builds:
    the named one, else the one a replay of it was admitted with, else production.
    None for any other creation, which keeps the source it sent. A LiveKit or phone
    creation naming an agent of another type is refused, so no version of it is
    pinned or reviewed; any other creation makes its own agent then, as before. A
    named version that is no version of the agent is refused, so no other version
    stands in for it, and so is a named version with nothing stored to build it
    from: the request's own settings never stand in for the version's. A LiveKit or
    phone creation is refused the same way when the version it would build, named
    or not, has nothing stored; a replay answers with its job. LiveKit is read as
    the launch reads it, ``auto`` with a LiveKit URL included."""
    from simulate.models import AgentVersion, HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import (
        VERSION_UNCHECKED,
        _connector_agent_type,
        connected_agent,
        version_build_refusal,
    )
    from simulate.services.hosted_harness_gateway import _effective_connector
    from simulate.services.voice_binding import workspace_scope_q

    metadata = payload.get("metadata") or {}
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
    except ValueError:
        return None
    definition = AgentDefinition.no_workspace_objects.filter(
        workspace_scope_q(workspace, organization_id),
        id=definition_id,
        organization_id=organization_id,
        deleted=False,
    ).first()
    if definition is None or not connected_agent(definition.id):
        return None
    refs = (payload.get("agent") or {}).get("secret_refs") or {}
    connector = _effective_connector(payload, refs)
    if (
        replayed_version_id is None
        and connector != "auto"
        and definition.agent_type != _connector_agent_type(connector)
    ):
        if connector not in CONFIGURED_CONNECTORS:
            # Vapi and Retell builds make their own agent then, as before.
            return None
        # A LiveKit or phone build does not run on an agent of another type:
        # refused before any of its versions is pinned or reviewed, and before an
        # agent is made in its place.
        raise _agent_type_refusal(definition, connector)
    named = metadata.get("agent_version_id")
    version_id = (
        named
        or replayed_version_id
        or getattr(definition.active_version or definition.latest_version, "id", None)
    )
    try:
        version_id = uuid.UUID(str(version_id))
    except ValueError:
        if named:
            raise _named_version_unreadable(metadata) from None
        return None
    version = AgentVersion.no_workspace_objects.filter(
        id=version_id, agent_definition_id=definition.id, deleted=False
    ).first()
    if named and version is None:
        raise _named_version_unreadable(metadata)
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition.id, agent_version_id=version_id
    ).first()
    if named and (refusal := version_build_refusal(definition.id, runtime)):
        raise _named_version_unbuildable(version, refusal)
    if (
        not named
        and replayed_version_id is None
        and version is not None
        and runtime is None
        and connector in CONFIGURED_CONNECTORS
    ):
        # Production has nothing stored for its worker or number: the request's
        # own settings never stand in for it.
        raise _named_version_unbuildable(version, VERSION_UNCHECKED)
    return _when_buildable(definition.id, runtime)


def _reused_build_runtime(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> Any:
    """The version a creation naming no agent builds when its source or assistant
    already has a connected agent (see ``_admitted_reuse``). None when no connected
    agent is reused."""
    admitted = _admitted_reuse(organization_id, workspace, payload)
    return admitted[1] if admitted is not None else None


def _admitted_reuse(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> tuple[Any, Any] | None:
    """What a creation naming no agent reuses when its source or assistant already
    has a connected agent: the match admission made, read from the request as
    submitted, and the runtime row of the version it reads: the version it names,
    else production. A named version is read through that agent, so the version
    reviewed, pinned and built is one; a version that is no version of it is
    refused. So is a named version with nothing stored to build it from, for a
    LiveKit or phone creation; any other creation reads production then, as before,
    and still builds the version it names. None when no connected agent is
    reused."""
    from simulate.models import AgentVersion
    from simulate.services.harness_agent_versions import (
        _side_row,
        admit_reuse,
        reuse_candidate,
        version_build_refusal,
    )

    workspace_id = getattr(workspace, "id", None)
    metadata = payload.get("metadata") or {}
    named = metadata.get("agent_version_id")
    if not named:
        return admit_reuse(organization_id, workspace_id, payload)
    candidate = reuse_candidate(organization_id, workspace_id, payload)
    if candidate is None:
        return None
    definition, match = candidate
    try:
        version_id = uuid.UUID(str(named))
    except ValueError:
        raise _named_version_unreadable(metadata) from None
    version = AgentVersion.no_workspace_objects.filter(
        id=version_id, agent_definition_id=definition.id, deleted=False
    ).first()
    if version is None:
        raise _named_version_unreadable(metadata)
    runtime = _side_row(version.id)
    if refusal := version_build_refusal(definition.id, runtime):
        from simulate.services.hosted_harness_gateway import _effective_connector

        # Read as the launch reads it: `auto` with a LiveKit URL is LiveKit.
        refs = (payload.get("agent") or {}).get("secret_refs") or {}
        if _effective_connector(payload, refs) not in CONFIGURED_CONNECTORS:
            # Vapi, Retell and repository builds bind such a version as before.
            production = admit_reuse(organization_id, workspace_id, payload)
            if production is None:
                return None
            reused, production_runtime = production
            return replace(reused, version_id=version.id), production_runtime
        raise _named_version_unbuildable(version, refusal)
    return replace(match, version_id=version.id), runtime


def _unstored_version_refusal(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> Any:
    """The refusal of a LiveKit or phone build naming an agent's version that has
    nothing stored to build it from, such as a draft saved with no settings: the
    request's own number, worker and prompt never stand in for the version's.
    None for any other creation. LiveKit is read as the launch reads it, ``auto``
    with a LiveKit URL included."""
    from simulate.models import AgentVersion, HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import VERSION_UNCHECKED
    from simulate.services.hosted_harness_gateway import _effective_connector
    from simulate.services.voice_binding import workspace_scope_q

    metadata = payload.get("metadata") or {}
    refs = (payload.get("agent") or {}).get("secret_refs") or {}
    if _effective_connector(payload, refs) not in CONFIGURED_CONNECTORS:
        return None
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
        version_id = uuid.UUID(str(metadata.get("agent_version_id") or ""))
    except ValueError:
        return None
    version = AgentVersion.no_workspace_objects.filter(
        id=version_id,
        deleted=False,
        agent_definition_id=definition_id,
        agent_definition__in=AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(workspace, organization_id)
        ),
        agent_definition__organization_id=organization_id,
        agent_definition__deleted=False,
    ).first()
    if (
        version is None
        or HarnessAgentVersionRuntime._base_manager.filter(
            agent_version_id=version.id
        ).exists()
    ):
        return None
    return _named_version_unbuildable(version, VERSION_UNCHECKED)


def _unowned_named_version_refusal(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> Any:
    """The refusal of a build naming a version of an agent that was never connected
    on the Agents page and not made by environments: the bind never builds one, so
    the creation refuses it before it is held, and the preflight reports it. A
    version that can't be read as one of that agent's is refused as unreadable."""
    from simulate.models import AgentVersion, HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import (
        VERSION_UNCHECKED,
        VERSION_UNOWNED,
        connected_agent,
        environment_owned,
        recorded_at_build,
        version_build_refusal,
    )
    from simulate.services.harness_versioning.versions import versioning_enabled
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.voice_binding import workspace_scope_q

    metadata = payload.get("metadata") or {}
    if (
        not versioning_enabled()
        or not metadata.get("agent_version_id")
        or metadata.get("adaptation")
    ):
        return None
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
    except ValueError:
        return None
    if (
        not AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(workspace, organization_id),
            id=definition_id,
            organization_id=organization_id,
            deleted=False,
        ).exists()
        or connected_agent(definition_id)
        or environment_owned(definition_id)
    ):
        return None
    try:
        version_id = uuid.UUID(str(metadata.get("agent_version_id")))
    except ValueError:
        return _named_version_unreadable(metadata)
    if not AgentVersion.no_workspace_objects.filter(
        id=version_id, agent_definition_id=definition_id, deleted=False
    ).exists():
        return _named_version_unreadable(metadata)
    runtime = HarnessAgentVersionRuntime._base_manager.filter(
        agent_version_id=version_id
    ).first()
    reason = (
        version_build_refusal(definition_id, runtime) or VERSION_UNCHECKED
        if recorded_at_build(runtime)
        else VERSION_UNOWNED
    )
    return HostedHarnessError(
        "version_not_buildable",
        "This agent version can't be built from here: its agent is not"
        " connected on the Agents page. Connect the agent to make a version"
        " that can be built",
        status_code=409,
        details={
            "reason": reason,
            "agent_version_id": str(metadata.get("agent_version_id")),
        },
    )


def _unstored_agent_refusal(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> Any:
    """The bind's refusal of a LiveKit or phone build naming an agent but no version
    of it, when the version it would build has nothing stored and the agent was not
    made by environments. Only a build with versioning on is bound, so None with
    it off, and for any other creation."""
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import (
        VERSION_UNCHECKED,
        _connector_agent_type,
        _production_version,
        environment_owned,
    )
    from simulate.services.harness_versioning.versions import versioning_enabled
    from simulate.services.hosted_harness_gateway import _effective_connector
    from simulate.services.voice_binding import workspace_scope_q

    metadata = payload.get("metadata") or {}
    agent = payload.get("agent") or {}
    if (
        not versioning_enabled()
        or metadata.get("agent_version_id")
        or metadata.get("adaptation")
    ):
        return None
    refs = agent.get("secret_refs") or {}
    if _effective_connector(payload, refs) not in CONFIGURED_CONNECTORS:
        return None
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
    except ValueError:
        return None
    definition = AgentDefinition.no_workspace_objects.filter(
        workspace_scope_q(workspace, organization_id),
        id=definition_id,
        organization_id=organization_id,
        deleted=False,
    ).first()
    # The agent the bind reaches: one able to run the connector asked for.
    connector = str(agent.get("connector") or "")
    if (
        definition is None
        or (
            connector != "auto"
            and definition.agent_type != _connector_agent_type(connector)
        )
        or environment_owned(definition.id)
    ):
        return None
    version = _production_version(definition.id)
    if (
        version is None
        or HarnessAgentVersionRuntime._base_manager.filter(
            agent_version_id=version.id
        ).exists()
    ):
        return None
    return _named_version_unbuildable(version, VERSION_UNCHECKED)


def _agent_type_refusal(definition: Any, connector: str) -> Any:
    from simulate.services.hosted_harness import HostedHarnessError

    return HostedHarnessError(
        "agent_type_mismatch",
        f"This agent is a {definition.agent_type} agent and can't be built on"
        f" {connector}, so nothing was built. Pick an agent of that type, or build"
        " without naming one.",
        status_code=409,
        details={
            "agent_definition_id": str(definition.id),
            "agent_type": str(definition.agent_type),
        },
    )


def _named_version_unbuildable(version: Any, reason: str) -> Any:
    from simulate.services.connected_agent_config import version_label
    from simulate.services.hosted_harness import HostedHarnessError

    label = version_label(version)
    subject = f"Version {label}" if label else "This version"
    return HostedHarnessError(
        "version_not_buildable",
        f"{subject} has no stored settings to build from, so nothing was built."
        " Pick a version that has them, then build again.",
        status_code=409,
        details={"reason": reason, "agent_version_id": str(version.id)},
    )


def _unchecked_version_refusal(
    organization_id: Any, workspace: Workspace | None, metadata: Mapping[str, Any]
) -> Any:
    """The refusal of a provider build naming an agent's version that has no checked
    settings to build from. It says what the build preflight says for that agent,
    read only where this request may read it."""
    from simulate.services.agent_versions import unchecked_version_message
    from simulate.services.harness_agent_versions import VERSION_UNCHECKED
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.voice_binding import workspace_scope_q

    definition: AgentDefinition | None = None
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
    except ValueError:
        pass
    else:
        definition = AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(workspace, organization_id),
            id=definition_id,
            organization_id=organization_id,
            deleted=False,
        ).first()
    return HostedHarnessError(
        "version_not_buildable",
        unchecked_version_message(definition, "This agent version"),
        status_code=409,
        details={
            "reason": VERSION_UNCHECKED,
            "agent_version_id": str(metadata.get("agent_version_id") or ""),
        },
    )


def _unbuilt_version_fix(refusal: Any) -> str:
    """What the preflight tells the person to do about a version the creation
    refuses."""
    from simulate.services.harness_agent_versions import VERSION_UNOWNED

    if refusal.code == "version_not_readable":
        return "Pick the version again, or another version, then build again"
    if (refusal.details or {}).get("reason") == VERSION_UNOWNED:
        return "Connect the agent on the Agents page, then build a version of it"
    return "Pick a version that has stored settings, then build again"


def _named_version_unreadable(metadata: dict[str, Any]) -> Any:
    from simulate.services.hosted_harness import HostedHarnessError

    return HostedHarnessError(
        "version_not_readable",
        "The agent version this build names couldn't be read, so nothing was"
        " built. Pick the version again, or another version, and build again.",
        status_code=409,
        details={"agent_version_id": str(metadata.get("agent_version_id") or "")},
    )


def _when_buildable(definition_id: Any, runtime: Any) -> Any:
    from simulate.services.harness_agent_versions import version_build_refusal

    return runtime if version_build_refusal(definition_id, runtime) is None else None


def _connected_build_source(runtime: Any, payload: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.agent_reading_sandbox import version_source
    from simulate.services.harness_agent_versions import apply_agent_version

    if runtime.source_kind not in (
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
    ):
        refs = (payload.get("agent") or {}).get("secret_refs") or {}
        apply_agent_version(payload, runtime)
        payload["agent"]["secret_refs"] = refs
        if adaptation := (payload.get("metadata") or {}).get("adaptation"):
            from simulate.services.harness_releases import agent_reference

            # Applying the connected version can add call-direction settings. Bind the
            # finalized configuration that publication will check, not the initial request.
            agent = payload["agent"]
            adaptation["agent"] = agent_reference(
                runtime.agent_version, agent["connector"], agent.get("config") or {}
            )
        return dict(payload.get("source") or {})
    source = {**(payload.get("source") or {}), **version_source(runtime)}
    entry = source_entry((runtime.agent_payload or {}).get("entry")) or source_entry(
        (payload.get("metadata") or {}).get("agent_entry")
    )
    if entry:
        source["entry"] = entry
    return source


def _legacy_reused_version_refusal(runtime: Any) -> Any:
    """Refusal when a reused agent version keeps its keys for its own builds."""
    from simulate.services.harness_agent_versions import (
        LEGACY_VERSION_REFUSAL,
        names_without_values,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    if runtime is None or not hasattr(runtime, "preflight_status"):
        return None
    names = names_without_values(runtime)
    if not names:
        return None
    return HostedHarnessError(
        "credential_missing",
        LEGACY_VERSION_REFUSAL,
        status_code=422,
        details={"names": names},
    )


def _with_reused_agent_names(runtime: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """A preflight of a creation that builds an agent connected already reads the
    names that agent's version holds as given: its keys are the ones built with. A
    row recorded at build lends its names to no such creation."""
    from simulate.services.harness_agent_versions import (
        agent_version_secret_ref,
        apply_agent_version,
        own_credential_set,
        recorded_at_build,
        version_credential_names,
    )

    if runtime is None or recorded_at_build(runtime) or not own_credential_set(runtime):
        return payload
    agent = payload["agent"]
    # A LiveKit version stored under its provider is applied too, as the creation
    # applies it.
    if configured_runtime(runtime):
        payload = {**payload}
        apply_agent_version(payload, runtime)
        agent = {**payload["agent"], "secret_refs": agent.get("secret_refs") or {}}
    refs = {
        **{
            name: agent_version_secret_ref(name)
            for name in version_credential_names(runtime)
        },
        **(agent.get("secret_refs") or {}),
    }
    return {**payload, "agent": {**agent, "secret_refs": refs}}


def _environment_build_runtime(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> Any:
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import environment_owned
    from simulate.services.voice_binding import workspace_scope_q

    metadata = payload.get("metadata") or {}
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
        version_id = uuid.UUID(str(metadata.get("agent_version_id") or ""))
    except ValueError:
        return None
    if not environment_owned(definition_id):
        return None
    return _when_buildable(
        definition_id,
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=definition_id,
            agent_definition__in=AgentDefinition.no_workspace_objects.filter(
                workspace_scope_q(workspace, organization_id)
            ),
            agent_version_id=version_id,
            agent_version__deleted=False,
            agent_definition__organization_id=organization_id,
            agent_definition__deleted=False,
        ).first(),
    )


def _build_runtime(
    organization_id: Any, workspace: Workspace | None, payload: dict[str, Any]
) -> Any:
    """The agent version a creation builds, as create finds it; None for any other creation."""
    try:
        return _connected_build_runtime(
            organization_id, workspace, payload
        ) or _environment_build_runtime(organization_id, workspace, payload)
    except (ValueError, ValidationError):
        return None


def _refuse_unpaired_browser_build(runtime: Any, payload: dict[str, Any]) -> None:
    """Refuse building an agent that needs a browser/desktop into an environment missing it.

    The version's stored reading says what it needs; a version not read yet is left to the build.
    """
    from simulate.services.browser_sites import (
        browser_sites_at_pin,
        refuse_unpaired_browser_agent,
    )
    from simulate.services.browser_surface import (
        has_browser_runtime_environment,
        has_desktop_runtime_environment,
    )

    if runtime is None:
        return
    refuse_unpaired_browser_agent(
        runtime.agent_version_id,
        browser_sites_at_pin(payload),
        desktop_enabled=has_desktop_runtime_environment(payload),
        browser_enabled=has_browser_runtime_environment(payload),
    )


def get_harness_provider():
    """Return the configured public harness backend."""
    name = str(getattr(settings, "HARNESS_PROVIDER", "hosted") or "hosted").lower()
    if name == "sandbox":
        return SandboxHarnessProvider()
    return HostedHarnessProvider()


def _refuse_while_workflow_exits(job: HostedHarnessJob) -> None:
    """Refuse to continue a parked copy while its paused gateway workflow is still exiting:
    starting that workflow id again would attach to it instead of launching the copy."""
    from simulate.services.hosted_harness import (
        HostedHarnessError,
        still_stopping_error,
    )
    from simulate.temporal.client import hosted_harness_gateway_workflow_running

    try:
        workflow_running = hosted_harness_gateway_workflow_running(str(job.id))
    except Exception as exc:
        raise HostedHarnessError(
            "scheduler_unavailable",
            "Hosted harness scheduler is unavailable",
            status_code=503,
            retryable=True,
        ) from exc
    if workflow_running:
        raise still_stopping_error(
            "customization",
            "This copy is still stopping. Try again in a moment.",
        )


def _usage_limit_response(exc: Exception) -> Response | None:
    """Translate EE metering refusals into the standard structured 402 response."""
    try:
        from ee.usage.exceptions import UsageLimitExceeded
    except ImportError:
        return None
    if not isinstance(exc, UsageLimitExceeded):
        return None
    from tfc.utils.general_methods import GeneralMethods

    response: Response = GeneralMethods().usage_limit_response(exc.check_result)
    return response


def call_usage_response(
    run_test: RunTest | None = None,
    test_execution: TestExecution | None = None,
    *,
    job: HostedHarnessJob | None = None,
    job_id: Any = None,
    action: str | None = None,
) -> Response | None:
    """The standard 402 when the org's call allowance is used up for a native run
    (``run_test``) or a harness job (``job``), else None. A ``job_id`` resolves
    within the run's organization."""
    from simulate.services import harness_usage

    if job is None and job_id and run_test is not None:
        job = HostedHarnessJob.no_workspace_objects.filter(
            id=job_id, organization_id=run_test.organization_id
        ).first()
    try:
        if run_test is not None:
            harness_usage.require_native_call_usage(
                run_test, test_execution, job=job, action=action
            )
        elif job is not None:
            harness_usage.require_harness_call_usage(job)
    except Exception as exc:
        response = _usage_limit_response(exc)
        if response is None:
            raise
        return response
    return None


_UNSET_ORG = object()


def request_organization(request):
    organization = _workspace_request_organization(request)
    if organization is not None or request is None:
        return organization
    raw_req = getattr(request, "_request", request)
    if (
        getattr(request, "organization", _UNSET_ORG) is not _UNSET_ORG
        or hasattr(request, "_authenticated_request_scope")
        or hasattr(raw_req, "_authenticated_request_scope")
    ):
        return None
    # In-process DRF APIClient.force_authenticate sets raw_req._force_auth_user
    # (never settable over HTTP); resolve the organization via
    # _resolve_organization without mutating workspace context so org-wide
    # force_authenticate requests keep workspace=None.
    if getattr(raw_req, "_force_auth_user", None) is not None:
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            from accounts.authentication import APIKeyAuthentication

            return APIKeyAuthentication()._resolve_organization(request, user)
    return None


def request_workspace(request):
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        return workspace

    # Session-authenticated UI requests do not always pass through the API-key
    # authentication hook that materializes ``request.workspace``. Resolve the
    # explicit workspace header here as a safe fallback, while preserving the
    # same organization and membership checks as the authentication layer.
    workspace_id = request.headers.get("X-Workspace-Id")
    if not workspace_id:
        return None

    organization = request_organization(request)
    if organization is None:
        raw_req = getattr(request, "_request", request)
        if (
            getattr(request, "organization", _UNSET_ORG) is _UNSET_ORG
            and not hasattr(request, "_authenticated_request_scope")
            and not hasattr(raw_req, "_authenticated_request_scope")
        ):
            user = getattr(request, "user", None)
            if user and getattr(user, "is_authenticated", False):
                from accounts.authentication import APIKeyAuthentication

                organization = APIKeyAuthentication()._resolve_organization(
                    request, user
                )
    cache_key = (
        workspace_id,
        getattr(organization, "id", None),
        getattr(getattr(request, "user", None), "id", None),
    )
    cached = getattr(request, "_harness_resolved_workspace", None)
    if cached is not None and cached[0] == cache_key:
        return cached[1]

    from rest_framework.exceptions import PermissionDenied

    from accounts.models.workspace import Workspace

    try:
        parsed_workspace_id = uuid.UUID(str(workspace_id))
    except (ValueError, TypeError):
        raise PermissionDenied("Access denied to this workspace") from None
    if organization is None:
        raise PermissionDenied("Access denied to this workspace")
    workspace = (
        Workspace.no_workspace_objects.select_related("organization")
        .filter(id=parsed_workspace_id, organization=organization, is_active=True)
        .first()
    )
    if workspace is None or not request.user.can_access_workspace(workspace):
        raise PermissionDenied("Access denied to this workspace")
    request._harness_resolved_workspace = (cache_key, workspace)
    return workspace


def scope_jobs(queryset, request):
    """Apply the exact tenant scope captured by the submitting request."""
    return queryset.filter(in_scope(request_workspace(request)))


def listed_environments(request):
    """The environments the caller's Environments list shows: what any list of them, or of
    what belongs to them, reads."""
    return scope_jobs(
        listed_environment_jobs().filter(organization=request_organization(request)),
        request,
    )


def _scoped_job(request, pk, *, preview_cache=False):
    """One job, or None, resolved under the caller's organization and workspace."""
    try:
        job_id = uuid.UUID(str(pk))
    except ValueError:
        return None
    organization = request_organization(request)
    if organization is None:
        return None
    jobs = scope_jobs(
        HostedHarnessJob.no_workspace_objects.filter(
            id=job_id, organization=organization
        ),
        request,
    )
    if preview_cache:
        from simulate.services.harness_releases import (
            first_with_world_preview_cache,
        )

        # The bounded preview's SQL only runs when the job holds a release
        # environment, and runs with PostgreSQL JIT off to avoid multi-second
        # LLVM compilation on stock PostgreSQL.
        return first_with_world_preview_cache(jobs)
    return jobs.first()


def _per_case_readable(job):
    """``job`` for a read that shows its cases, or None for a verify run: its
    held-back cases are read as counts only, through the job read."""
    if job is not None and job.verify_of_id is not None:
        return None
    return job


def _validate_secret_refs_hosted(secret_refs: dict) -> None:
    """Reject secret references that the managed gateway cannot materialize.

    Platform-vault target-provider references work for every managed sandbox provider. Other
    managers return a typed error rather than failing later inside a sandbox.
    """
    from simulate.services.hosted_harness import HostedHarnessError

    for alias, ref in secret_refs.items():
        manager = ref.get("manager", "")
        if manager != "platform-vault":
            raise HostedHarnessError(
                "secret_manager_unsupported",
                f"secret manager {manager!r} for alias {alias!r} is not supported "
                "by the hosted provider; use platform-vault target_provider refs",
                status_code=422,
            )


def _created_browser_sites(payload: dict[str, Any]) -> list[str]:
    """The sites a create request gives its browser, read strictly; none without a browser.

    A ``browser`` section names at least one site. A wrong list is refused here, with a coded
    400, before anything is stored or any sandbox starts. Legacy ``metadata.browser_allowed_sites``
    is read through the same strict validator.
    """
    from simulate.services.browser_sites import browser_sites, browser_sites_at_pin

    browser = payload.get("browser")
    if browser is not None:
        return browser_sites(
            browser.get("allowed_sites") if isinstance(browser, dict) else None
        )
    return browser_sites_at_pin(payload)


def _validate_known_hosted_egress(payload: dict[str, Any], callback_url: str) -> None:
    """Reject an egress set unsupported by the configured sandbox provider."""
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import (
        _authoring_ttl_seconds,
        _execution_ttl_seconds,
        _hostname_from_url,
        _known_simulator_egress_inputs,
        _resolved_egress_domains,
        _validate_egress_domains,
        _validate_resolved_egress_domains,
    )
    from simulate.services.hosted_sandbox import (
        SandboxProviderConfigurationError,
        sandbox_egress_domain_limit,
        sandbox_provider_name,
        sandbox_runtime_policy,
        validate_sandbox_requirements,
    )

    security = payload.get("security") or {}
    customer_domains = security.get("allowed_egress_domains") or []
    agent = payload.get("agent") or {}
    secret_refs = agent.get("secret_refs") or {}
    # Admission has references, not decrypted values. An alias is enough to
    # account for static provider dependencies; launch resolves value-derived
    # connector endpoints authoritatively.
    target_inputs = {str(alias): "" for alias in secret_refs}
    _validate_egress_domains(customer_domains)
    domains = _resolved_egress_domains(
        payload,
        target_inputs,
        _known_simulator_egress_inputs(),
        _hostname_from_url(callback_url),
        browser_sites=_created_browser_sites(payload),
    )
    _validate_resolved_egress_domains(
        domains, max_domains=sandbox_egress_domain_limit()
    )
    runtime = payload["runtime"]
    policy = sandbox_runtime_policy()
    disk_gb = policy.fixed_resources[2] if policy.fixed_resources else 10
    provider_name = sandbox_provider_name()
    max_ttl_seconds = max(
        _authoring_ttl_seconds(provider_name),
        _execution_ttl_seconds(runtime, provider_name),
    )
    try:
        validate_sandbox_requirements(
            runtime["cpu_units"],
            runtime["memory_mb"],
            disk_gb,
            max_ttl_seconds,
        )
    except SandboxProviderConfigurationError as exc:
        raise HostedHarnessError(
            "sandbox_requirements_unsupported",
            str(exc),
            status_code=422,
        ) from exc


_DESIGN_REVIEW_READ_KEYS = ("status", "created_at", "approved_at")


def _public_metadata(value):
    if isinstance(value, dict):
        public = {
            key: _public_metadata(item)
            for key, item in value.items()
            if key
            not in {
                "object_key",
                "source_review_basis",
                "source_review_receipt",
                "assigned_source_cases",
                "design_source_pin",
                "design_source_selection",
                "build_source_selection",
                "build_source_pin",
                "source_review_documents",
                "build_user_inputs",
                "verify_held_back",
            }
            and not key.endswith("_object_key")
        }
        basis = value.get("source_review_basis")
        if value.get("design_source_selection") and isinstance(
            public.get("design"), dict
        ):
            public["design"].pop("documents", None)
        if isinstance(basis, dict) and isinstance(basis.get("revision"), int):
            public["source_review_basis"] = {
                "revision": basis["revision"],
                "schema_digest": basis.get("schema_digest"),
            }
        return public
    if isinstance(value, list):
        return [_public_metadata(item) for item in value]
    return value


_PRIVATE_FAILURE_DETAILS = frozenset({"process_logs", "guest_log_tail"})


def _public_failure(failure):
    if not isinstance(failure, dict) or not isinstance(failure.get("details"), dict):
        return failure
    details = {
        key: value
        for key, value in failure["details"].items()
        if key not in _PRIVATE_FAILURE_DETAILS
    }
    return {**failure, "details": details}


def _is_environment_build(job: HostedHarnessJob) -> bool:
    metadata = (job.payload or {}).get("metadata")
    return (
        job.environment_id is None
        and getattr(job, "verify_of_id", None) is None
        and getattr(job, "fix_run_id", None) is None
        and not (
            isinstance(metadata, Mapping) and bool(metadata.get("simulation_only"))
        )
    )


class _Unset:
    pass


_UNSET = _Unset()


def _source_review_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _source_reviews_for_jobs(
    jobs: Sequence[HostedHarnessJob],
) -> dict[uuid.UUID, HarnessSourceReview]:
    """Batch-load the source review needed by ``_metadata_for_read`` and ``job_stage_for``."""
    from simulate.models import HarnessSourceReview
    from simulate.services.harness_environment import (
        _SOURCE_REVIEW_OWNERS,
        _job_waits_on_source_review,
    )

    wanted_by_job: dict[uuid.UUID, uuid.UUID] = {}
    fallback_owner_ids: list[uuid.UUID] = []
    for job in jobs:
        metadata = (job.payload or {}).get("metadata") or {}
        has_selection = isinstance(metadata, dict) and bool(
            metadata.get("design_source_selection")
            or metadata.get("build_source_selection")
        )
        waiting = _job_waits_on_source_review(job)
        if not has_selection and not waiting:
            continue
        review_id = (
            _source_review_uuid(metadata.get("source_review_id"))
            if isinstance(metadata, dict)
            else None
        )
        if review_id is not None:
            wanted_by_job[job.id] = review_id
        elif waiting:
            fallback_owner_ids.append(job.id)

    if not wanted_by_job and not fallback_owner_ids:
        return {}

    query = Q()
    if wanted_by_job:
        query |= Q(pk__in=list(set(wanted_by_job.values())))
    if fallback_owner_ids:
        query |= Q(
            owner_id__in=fallback_owner_ids,
            owner_kind__in=_SOURCE_REVIEW_OWNERS,
            state__in=(
                HarnessSourceReview.State.READING,
                HarnessSourceReview.State.NEEDS_REPAIR,
                HarnessSourceReview.State.ACCEPTING,
            ),
        )
    rows = list(
        HarnessSourceReview.objects.filter(query).only(
            "id",
            "owner_id",
            "owner_kind",
            "organization_id",
            "workspace_id",
            "state",
            "revision",
            "draft_digest",
            "basis",
            "preview",
        )
    )
    rows_by_id = {row.id: row for row in rows}
    fallback_by_owner: dict[uuid.UUID, HarnessSourceReview] = {}
    for row in rows:
        if row.owner_kind in _SOURCE_REVIEW_OWNERS and row.state in (
            HarnessSourceReview.State.READING,
            HarnessSourceReview.State.NEEDS_REPAIR,
            HarnessSourceReview.State.ACCEPTING,
        ):
            fallback_by_owner.setdefault(row.owner_id, row)

    by_job: dict[uuid.UUID, HarnessSourceReview] = {}
    for job in jobs:
        wanted_id = wanted_by_job.get(job.id)
        if wanted_id is not None:
            matched = rows_by_id.get(wanted_id)
            if (
                matched is not None
                and matched.organization_id == job.organization_id
                and matched.workspace_id == job.workspace_id
            ):
                by_job[job.id] = matched
        elif job.id in fallback_by_owner:
            by_job[job.id] = fallback_by_owner[job.id]
    return by_job


def _source_for_read(source: Any) -> Any:
    """Return a job source payload with inline environment values omitted."""
    if not isinstance(source, dict):
        return source
    return {key: value for key, value in source.items() if key != "environment_values"}


def _metadata_for_read(
    job: HostedHarnessJob,
    outputs: list[Any] | None = None,
    *,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> dict[str, Any]:
    from simulate.held_back_metadata import FULL_SCOPE_READ_AT, HELD_BACK_METADATA_KEY

    metadata = _public_metadata(job.payload.get("metadata", {}))
    if isinstance(metadata, dict):
        metadata.pop(FULL_SCOPE_READ_AT, None)
        held = metadata.get(HELD_BACK_METADATA_KEY)
        if isinstance(held, dict):
            held.pop(
                "full_scope_read", None
            )  # Never publish an old key receipt either.
    if (
        isinstance(metadata, dict)
        and metadata.get("source_review_id")
        and (
            job.payload["metadata"].get("design_source_selection")
            or job.payload["metadata"].get("build_source_selection")
        )
    ):
        summary: Mapping[str, Any] | None = None
        if not isinstance(source_review, _Unset):
            if (
                source_review is not None
                and str(source_review.id) == str(metadata["source_review_id"])
                and source_review.organization_id == job.organization_id
                and source_review.workspace_id == job.workspace_id
            ):
                summary = {
                    "state": source_review.state,
                    "revision": source_review.revision,
                    "draft_digest": source_review.draft_digest,
                    "basis__schema_digest": (source_review.basis or {}).get(
                        "schema_digest"
                    ),
                    "preview": source_review.preview,
                }
        else:
            from simulate.models import HarnessSourceReview

            summary = (
                HarnessSourceReview.objects.filter(
                    pk=metadata["source_review_id"],
                    organization_id=job.organization_id,
                    workspace=job.workspace_id,
                )
                .values(
                    "state",
                    "revision",
                    "draft_digest",
                    "basis__schema_digest",
                    "preview",
                )
                .first()
            )
        if summary:
            from simulate.services.harness_source_preview import (
                blocking_diagnostic_codes,
                is_applying_source_review,
                is_failed_source_review,
            )

            metadata["source_review"] = {
                "id": str(metadata["source_review_id"]),
                "state": summary["state"],
                "revision": summary["revision"],
                "draft_digest": summary["draft_digest"],
                "schema_digest": summary["basis__schema_digest"],
                "applying": is_applying_source_review(
                    summary["state"], summary["preview"], summary["draft_digest"]
                ),
                "failed": is_failed_source_review(
                    summary["state"], summary["preview"], summary["draft_digest"]
                ),
                "blocking_codes": blocking_diagnostic_codes(summary["preview"]),
            }
    if isinstance(metadata, dict) and isinstance(metadata.get("design_review"), dict):
        from simulate.services.harness_design_review import has_review_sources

        if has_review_sources(job):
            from simulate.services.harness_design_review_sources import source_items

            metadata["review_sources"] = source_items(job)
        review = metadata["design_review"]
        metadata = {
            **metadata,
            "design_review": {key: review.get(key) for key in _DESIGN_REVIEW_READ_KEYS},
        }
    renamed = str(job.name or "").strip()
    if isinstance(metadata, dict) and renamed:
        # A name set through the rename endpoint wins, as on the environments list.
        metadata = {
            **metadata,
            "name": renamed,
            **({"agent_name": renamed} if metadata.get("agent_name") else {}),
        }
    if isinstance(metadata, dict):
        from simulate.services.browser_surface import has_live_sites
        from simulate.services.hosted_harness import authored_contract_data

        contract = authored_contract_data(job, outputs)
        if has_live_sites(job.payload, contract, is_payload=True):
            metadata = {**metadata, "rl_blocked_reason": "live_site"}
        elif metadata.get("rl_blocked_reason") == "live_site":
            metadata = {k: v for k, v in metadata.items() if k != "rl_blocked_reason"}
    if not isinstance(metadata, dict) or "observability_refusal" not in metadata:
        return metadata
    if not job.run_test_id:
        return metadata
    # The saved refusal is a snapshot; the page must follow the agent's current switch.
    enabled = (
        RunTest.no_workspace_objects.filter(id=job.run_test_id)
        .values_list("agent_definition__observability_provider__enabled", flat=True)
        .first()
    )
    if enabled is not True:
        return metadata
    return {k: v for k, v in metadata.items() if k != "observability_refusal"}


def _retry_from(job: HostedHarnessJob) -> str | None:
    from simulate.services.harness_build_retry import resume_point, retryable

    return resume_point(job) if retryable(job) else None


def _public_build_checkpoint(job: HostedHarnessJob) -> dict[str, Any] | None:
    from simulate.services.harness_build_checkpoint import build_checkpoint_of

    cp = build_checkpoint_of(job)
    if not cp:
        return None
    return {
        "resume_stage": cp.get("resume_stage"),
        "failed_stage": cp.get("failed_stage"),
        "completed_stages": list(cp.get("completed_stages") or []),
        "saved_at": cp.get("saved_at"),
        "rounds": int(cp.get("rounds") or 0),
        "reason": cp.get("reason"),
    }


_CUSTOMER_EVENT_TYPES = frozenset(
    {
        "stage_changed",
        "scenario_started",
        "scenario_retried",
        "call_connected",
        "log",
        "terminal",
    }
)


def _sanitize_customer_event(
    event_dict: dict[str, Any],
    *,
    attempt_id: Any,
    pub_failure: dict[str, Any] | None,
    can_retry: bool = False,
) -> dict[str, Any]:
    from simulate.services.harness_failure_attribution import (
        public_failure_for_dict,
        sanitize_payload_strings,
        sanitize_public_text,
    )

    event_type = event_dict.get("type")
    payload = event_dict.get("payload")
    if not isinstance(payload, dict):
        return event_dict
    # L3: closed key projection per allowlisted customer event type so no raw
    # diagnostic or extra guest key can reach non-staff viewers.
    if event_type == "stage_changed":
        clean_payload: dict[str, Any] = sanitize_payload_strings(
            {k: payload[k] for k in ("from", "to") if k in payload},
            attempt_id=attempt_id,
        )
    elif event_type in ("scenario_started", "scenario_retried"):
        clean_payload = sanitize_payload_strings(
            {k: payload[k] for k in ("scenario_key",) if k in payload},
            attempt_id=attempt_id,
        )
    elif event_type == "call_connected":
        clean_payload = sanitize_payload_strings(
            {
                k: payload[k]
                for k in ("scenario_key", "provider_call_id")
                if k in payload
            },
            attempt_id=attempt_id,
        )
    elif event_type == "terminal":
        clean_payload = sanitize_payload_strings(
            {k: payload[k] for k in ("stage", "reason") if k in payload},
            attempt_id=attempt_id,
        )
        if "failure" in payload:
            clean_payload["failure"] = (
                (
                    pub_failure
                    or public_failure_for_dict(payload["failure"], can_retry=can_retry)
                )
                if payload["failure"] is not None
                else None
            )
    elif event_type == "log":
        clean_payload = {
            "level": payload.get("level"),
            "message": sanitize_public_text(
                str(payload.get("message") or ""), attempt_id=attempt_id
            ),
        }
    else:
        clean_payload = {}
    return {**event_dict, "payload": clean_payload}


_CUSTOMER_RECEIPT_FAILURE_KEYS = frozenset({"domain", "stage", "code", "retryable"})
_SAFE_RECEIPT_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")


def _sanitize_customer_receipt(body: Any) -> Any:
    from simulate.services.harness_failure_attribution import (
        public_sentence_for_receipt_failure,
        sanitize_payload_strings,
        sanitize_public_text,
    )

    if not isinstance(body, dict):
        return body

    cleaned: dict[str, Any] = dict(body)
    if "failure" in cleaned and cleaned["failure"] is not None:
        failure = cleaned["failure"]
        if isinstance(failure, dict):
            clean_failure: dict[str, Any] = {}
            for k in ("domain", "stage", "code"):
                v = failure.get(k)
                if isinstance(v, str) and _SAFE_RECEIPT_TOKEN_RE.match(v):
                    clean_failure[k] = v
            if isinstance(failure.get("retryable"), bool):
                clean_failure["retryable"] = failure["retryable"]
            clean_failure["message"] = public_sentence_for_receipt_failure(failure)
            cleaned["failure"] = clean_failure
        else:
            cleaned["failure"] = {
                "message": public_sentence_for_receipt_failure(None),
            }

    def _scrub_receipt_text(value: Any) -> Any:
        if isinstance(value, str):
            if not _SAFE_RECEIPT_TOKEN_RE.match(value):
                return sanitize_public_text(value)
            return value
        return sanitize_payload_strings(value)

    for top_field in ("stop_reason", "reason"):
        if cleaned.get(top_field) is not None:
            cleaned[top_field] = _scrub_receipt_text(cleaned[top_field])

    benchmark_verdict = cleaned.get("benchmark_verdict")
    if (
        isinstance(benchmark_verdict, dict)
        and benchmark_verdict.get("reason") is not None
    ):
        cleaned["benchmark_verdict"] = {
            **benchmark_verdict,
            "reason": _scrub_receipt_text(benchmark_verdict["reason"]),
        }

    call = cleaned.get("call")
    if isinstance(call, dict):
        next_call: dict[str, Any] | None = None
        if call.get("stop_reason") is not None:
            next_call = {
                **call,
                "stop_reason": _scrub_receipt_text(call["stop_reason"]),
            }
        target_metrics = call.get("target_metrics")
        if (
            isinstance(target_metrics, dict)
            and target_metrics.get("provider_end_reason") is not None
        ):
            base_call = next_call if next_call is not None else dict(call)
            base_call["target_metrics"] = {
                **target_metrics,
                "provider_end_reason": _scrub_receipt_text(
                    target_metrics["provider_end_reason"]
                ),
            }
            next_call = base_call
        if next_call is not None:
            cleaned["call"] = next_call

    for field in ("evaluations", "sub_goals"):
        value = cleaned.get(field)
        if value is not None:
            cleaned[field] = sanitize_payload_strings(value)

    return cleaned


def _scenario_doc_is_registered(
    doc: Any,
    *,
    registered_keys: set[str],
    registered_key_tokens: set[str],
    registered_name_tokens: set[str],
) -> bool:
    """Whether a scenario stage-output entry already has a durable scenario row."""
    if not isinstance(doc, Mapping):
        return False
    from simulate.services.hosted_harness_gateway import _scenario_token

    raw_key = str(doc.get("scenario_key") or "").strip()
    if raw_key:
        if raw_key in registered_keys:
            return True
        key_token = _scenario_token(raw_key)
        return bool(key_token and key_token in registered_key_tokens)
    folder_token = _scenario_token(doc.get("folder"))
    if folder_token and folder_token in registered_key_tokens:
        return True
    name_token = _scenario_token(doc.get("name"))
    return bool(
        name_token
        and (
            name_token in registered_name_tokens or name_token in registered_key_tokens
        )
    )


def _filter_registered_scenario_stage_outputs(
    job: HostedHarnessJob,
    stage_outputs: list[Any],
) -> list[Any]:
    """Serve scenario stage-output documents only once durably registered.

    Prevents job detail reads from exposing generated scenario documents before
    a durable ``HostedHarnessScenario`` row exists with its creation timestamp.
    """
    has_scenario_docs = any(
        isinstance(item, Mapping)
        and item.get("kind") == "scenarios"
        and bool(item.get("data"))
        for item in stage_outputs
    )
    if not has_scenario_docs:
        return stage_outputs

    from simulate.services.hosted_harness_gateway import _scenario_token

    scope_job_ids: list[uuid.UUID] = [job.id]
    if job.environment_id is not None:
        scope_job_ids.append(job.environment_id)
    rows = list(
        HostedHarnessScenario.all_objects.filter(job_id__in=scope_job_ids).values_list(
            "scenario_key", "name"
        )
    )
    registered_keys = {scenario_key for scenario_key, _ in rows if scenario_key}
    registered_key_tokens = {
        token for scenario_key, _ in rows if (token := _scenario_token(scenario_key))
    }
    registered_name_tokens = {
        token for _, name in rows if (token := _scenario_token(name))
    }

    filtered_outputs: list[Any] = []
    for item in stage_outputs:
        if not (isinstance(item, Mapping) and item.get("kind") == "scenarios"):
            filtered_outputs.append(item)
            continue
        data = item.get("data")
        if not data:
            filtered_outputs.append(item)
            continue
        if not isinstance(data, list) or not rows:
            continue
        registered_docs = [
            doc
            for doc in data
            if _scenario_doc_is_registered(
                doc,
                registered_keys=registered_keys,
                registered_key_tokens=registered_key_tokens,
                registered_name_tokens=registered_name_tokens,
            )
        ]
        if not registered_docs:
            continue
        if len(registered_docs) == len(data):
            filtered_outputs.append(item)
        else:
            filtered_outputs.append({**item, "data": registered_docs})
    return filtered_outputs


def serialize_job(
    job: HostedHarnessJob,
    *,
    events_after: int | None = None,
    turn_totals: dict[uuid.UUID, float] | None = None,
    audience: str = "customer",
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> dict[str, Any]:
    from simulate.services.harness_build_checkpoint import build_input_request_of
    from simulate.services.harness_build_diagnosis import diagnose_build_failure
    from simulate.services.harness_cancel import cancel_status
    from simulate.services.harness_environment import (
        _SOURCE_REVIEW_OWNERS,
        job_stage_for,
    )
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_failure,
    )
    from simulate.services.harness_usage import harness_consumption
    from simulate.services.harness_versioning.read import versioning_flags
    from simulate.services.harness_versioning.upgrade_state import backfill_state
    from simulate.services.hosted_harness_read_scrub import (
        JOB_METADATA_SAFE_KEYS,
        resolve_job_read_scrub_context,
        scrub_text_for_read,
        scrub_value_for_read,
    )

    attr_on = attribution_enabled()
    customer_view = attr_on and audience != "staff"

    attempt = job.attempts.order_by("-attempt_number").first()
    scrub_ctx = resolve_job_read_scrub_context(
        job,
        attempt_id=attempt.id if attempt else None,
        has_attempt=attempt is not None,
    )
    cycle_start = (job.payload.get("metadata") or {}).get("attempt_cycle_start")
    if type(cycle_start) is not int or cycle_start < 1:
        cycle_start = 1
    current_attempt = (
        attempt if attempt and attempt.attempt_number >= cycle_start else None
    )
    retry_from_val = _retry_from(job)
    pub_failure = (
        public_failure(
            job, attempt=current_attempt, can_retry=(retry_from_val is not None)
        )
        if attr_on
        else None
    )
    events: list[dict[str, Any]] = []
    if attempt:
        recent = list(attempt.events.filter(accepted=True).order_by("-sequence")[:100])
        for event in reversed(recent):
            if customer_view and event.event_type not in _CUSTOMER_EVENT_TYPES:
                continue
            event_dict = {
                "event_id": event.event_id,
                "sequence": event.sequence,
                "stage": event.stage,
                "type": event.event_type,
                "payload": event.payload,
                "emitted_at": event.emitted_at.isoformat(),
            }
            if customer_view:
                event_dict = _sanitize_customer_event(
                    event_dict,
                    attempt_id=attempt.id,
                    pub_failure=pub_failure,
                    can_retry=(retry_from_val is not None),
                )
            event_dict["payload"] = scrub_value_for_read(
                event_dict.get("payload"), scrub_ctx
            )
            events.append(event_dict)
    # Stage outputs — persisted authoritative snapshots from verified bundle.
    stage_outputs_qs = HostedHarnessStageOutput.no_workspace_objects.filter(
        job=job
    ).order_by("created_at")[:20]
    stage_outputs = [
        {
            "id": str(so.id),
            "title": so.title,
            "summary": so.summary,
            "kind": so.kind,
            "data": so.data,
        }
        for so in stage_outputs_qs
    ]
    if not stage_outputs:
        from simulate.services.harness_releases import (
            bounded_cached_world,
            composition_stage_outputs,
            numeric_sample_cell_dropped,
            stored_large_integer_cells,
            world_cache_value,
        )

        preview_cache = getattr(job, "world_preview_cache", None)
        if preview_cache is None:
            cached, trimmed = job.stage_outputs, False
        else:
            cached, trimmed = preview_cache
        cached = cached or []
        stage_outputs = [bounded_cached_world(output) for output in cached]
        if job.state == HostedHarnessJob.State.COMPLETED:
            if not stage_outputs:
                stage_outputs = composition_stage_outputs(job, cache=True)
            elif trimmed or stage_outputs != cached:
                # A trimmed read fetches only where the stored samples hold
                # large integers, so no sample left out of the budget crosses.
                offsets = stored_large_integer_cells(job.id) if trimmed else []
                if numeric_sample_cell_dropped(offsets, stage_outputs):
                    # The cache was written without the REAL marker and the
                    # projection nulled a valid number; rebuild from the sealed
                    # world rather than writing the nulls back.
                    stage_outputs = composition_stage_outputs(job, cache=True)
                else:
                    HostedHarnessJob.no_workspace_objects.filter(
                        id=job.id, updated_at=job.updated_at
                    ).update(stage_outputs=world_cache_value(stage_outputs))
    stage_outputs = _filter_registered_scenario_stage_outputs(job, stage_outputs)
    stage_outputs = scrub_value_for_read(stage_outputs, scrub_ctx)
    # Scenarios — bounded to job.scenario_count.
    scenario_regs = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=job)
        .select_related("call_execution")
        .order_by("created_at")[: job.scenario_count]
    )
    scenarios = [_scenario_row(reg) for reg in scenario_regs]
    # Receipts — bounded.
    receipt_qs = HostedHarnessReceipt.no_workspace_objects.filter(job=job).order_by(
        "created_at"
    )[: job.scenario_count]
    receipt_rows = list(receipt_qs)
    sanitize_receipts = audience != "staff"
    receipts = (
        [_sanitize_customer_receipt(r.body) for r in receipt_rows]
        if sanitize_receipts
        else [r.body for r in receipt_rows]
    )
    receipts = scrub_value_for_read(receipts, scrub_ctx)
    # A receipt and a started event name a trial by its execution key where the job runs executions.
    registered_keys = {reg.scenario_key for reg in scenario_regs} | set(
        HostedHarnessExecution.no_workspace_objects.filter(job=job).values_list(
            "execution_key", flat=True
        )
    )
    finished = {
        row.body.get("scenario_key")
        for row in receipt_rows
        if current_attempt
        and row.attempt_number == current_attempt.attempt_number
        and isinstance(row.body, dict)
        and isinstance(row.body.get("scenario_key"), str)
        and row.body["scenario_key"] in registered_keys
    }
    started = set()
    if current_attempt:
        started = set(
            current_attempt.events.filter(
                accepted=True,
                event_type="scenario_started",
                payload__scenario_key__in=registered_keys,
            )
            .values_list("payload__scenario_key", flat=True)
            .distinct()
        ) - {None}
    terminal = job.state in {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
    active = 0 if terminal else len(started - finished)
    queued = 0 if terminal else max(0, job.scenario_count - len(finished) - active)
    platform = {
        "run_test_id": str(job.run_test_id) if job.run_test_id else None,
        "test_execution_id": str(job.test_execution_id)
        if job.test_execution_id
        else None,
        "url": (
            f"/dashboard/simulate/test/{job.run_test_id}/{job.test_execution_id}/call-details"
            if job.run_test_id and job.test_execution_id
            else None
        ),
    }
    runtime: dict[str, Any] = {}
    if attempt:
        if attempt.provider_ref and not customer_view:
            runtime["sandbox_id"] = attempt.provider_ref
        if attempt.diagnostics_object_key or attempt.diagnostics_error:
            if customer_view:
                if attempt.diagnostics_object_key:
                    diagnostics: dict[str, Any] = {
                        "size": attempt.diagnostics_size or 0,
                        "final": bool(attempt.diagnostics_final),
                    }
                    if attempt.diagnostics_captured_at:
                        diagnostics["captured_at"] = (
                            attempt.diagnostics_captured_at.isoformat()
                        )
                    runtime["diagnostics"] = diagnostics
            else:
                diagnostics = {
                    "size": attempt.diagnostics_size or 0,
                    "final": bool(attempt.diagnostics_final),
                    "error": scrub_text_for_read(
                        attempt.diagnostics_error or "", scrub_ctx
                    ),
                }
                if attempt.diagnostics_object_key:
                    diagnostics["object_key"] = attempt.diagnostics_object_key
                if attempt.diagnostics_sha256:
                    diagnostics["sha256"] = attempt.diagnostics_sha256
                if attempt.diagnostics_captured_at:
                    diagnostics["captured_at"] = (
                        attempt.diagnostics_captured_at.isoformat()
                    )
                runtime["diagnostics"] = diagnostics
    # Surface the resolved transport connector so the environments list can show
    # the agent Type (voice/chat). ``resolve_authored_connector`` pins a concrete
    # connector (e.g. "livekit") on the payload during authoring; before that it
    # is "auto" and the type genuinely is not known yet.
    _agent_cfg = job.payload.get("agent") or {}
    _connector = str(_agent_cfg.get("connector") or "").strip().lower()
    detected_connectors = [_connector] if _connector and _connector != "auto" else []
    # Parallelism surfacing (C4 §6). ``requested`` is the immutable stored intent;
    # ``effective`` and ``degrade_reasons`` come from the LATEST attempt's
    # attempt-level projection (updated at ingestion), never the 100-event window
    # a long run evicts. A new attempt starts cleared, so this reflects the
    # current attempt only. With no degrade event, effective == requested.
    _runtime = job.payload.get("runtime") or {}
    _requested_parallelism = _runtime.get("parallelism") or 1
    _clamp = (job.payload.get("metadata") or {}).get("parallelism_clamped") or {}
    if not isinstance(_clamp, dict):
        _clamp = {}
    _admitted = _clamp.get("admitted", 1 if _clamp else _requested_parallelism)
    if type(_admitted) is not int or _admitted < 1:
        _admitted = 1
    _admitted = min(_admitted, _requested_parallelism)
    _effective = attempt.effective_parallelism if attempt else None
    _degrade_reasons = list(attempt.degrade_reasons or []) if attempt else []
    conversation = HostedHarnessConversation.no_workspace_objects.filter(
        job=job
    ).first()
    if conversation is not None:
        conversation.job = job
    resolved_review: HarnessSourceReview | None = (
        _source_reviews_for_jobs([job]).get(job.id)
        if isinstance(source_review, _Unset)
        else source_review
    )
    stage_review: HarnessSourceReview | None = (
        resolved_review
        if resolved_review is not None
        and resolved_review.owner_id == job.pk
        and resolved_review.owner_kind in _SOURCE_REVIEW_OWNERS
        else None
    )
    # The contract comes from the bounded preview when the column is deferred.
    preview = getattr(job, "world_preview_cache", None)
    public_metadata = _metadata_for_read(
        job,
        None if preview is None else (preview[0] or []),
        source_review=resolved_review,
    )
    if public_metadata.get("customization"):
        from simulate.services.harness_releases import continuable_customization

        public_metadata["customization_can_continue"] = continuable_customization(
            job, conversation
        )
    from simulate.services.sandbox_admission import get_capacity_queue_summary

    capacity_queue = get_capacity_queue_summary(job)
    consumption = harness_consumption(job, turn_totals=turn_totals)
    sanitized_failure = scrub_value_for_read(
        job.failure if audience == "staff" else _public_failure(job.failure),
        scrub_ctx,
    )
    scrubbed_pub_failure = (
        scrub_value_for_read(pub_failure, scrub_ctx)
        if pub_failure is not None
        else None
    )
    failure_summary = (
        None
        if customer_view
        else (
            scrub_value_for_read(
                diagnose_build_failure(
                    sanitized_failure, attempt_id=attempt.id if attempt else None
                ),
                scrub_ctx,
            )
            if _is_environment_build(job)
            else None
        )
    )
    return {
        "job": {
            "job_id": str(job.id),
            "run_id": str(job.run_id),
            "source": _source_for_read(job.payload["source"]),
            "metadata": scrub_value_for_read(
                public_metadata,
                scrub_ctx,
                safe_keys=JOB_METADATA_SAFE_KEYS,
                redact_sensitive_keys=False,
            ),
            **(
                {
                    "source_review": {
                        key: public_metadata["source_review"][key]
                        for key in (
                            "id",
                            "state",
                            "revision",
                            "draft_digest",
                            "schema_digest",
                        )
                    }
                }
                if public_metadata.get("source_review")
                else {}
            ),
            "runtime": {
                "parallelism": _requested_parallelism,
                "cpu_units": _runtime.get("cpu_units"),
            },
            "run_test_id": str(job.run_test_id) if job.run_test_id else None,
            "test_execution_id": str(job.test_execution_id)
            if job.test_execution_id
            else None,
        },
        "parallelism": {
            "requested": _requested_parallelism,
            "admitted": _admitted,
            "effective": min(_effective, _admitted)
            if _effective is not None
            else _admitted,
            "degrade_reasons": _degrade_reasons,
        },
        "status": {
            "state": job.state,
            "stage": (
                HostedHarnessJob.State.WAITING_FOR_CAPACITY
                if job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
                else job_stage_for(job, source_review=stage_review)
            ),
            "capacity_queue": capacity_queue,
            "updated_at": job.updated_at.isoformat(),
            "attempt": attempt.attempt_number if attempt else 0,
            "attempt_started_at": attempt.created_at.isoformat() if attempt else None,
            "completed_scenarios": job.completed_count,
            "failed_scenarios": job.failed_count,
            "active_scenarios": active,
            "queued_scenarios": queued,
            "total_scenarios": job.scenario_count,
            "deadline_at": job.deadline_at.isoformat(),
            "cancel_requested_at": (
                job.cancel_requested_at.isoformat() if job.cancel_requested_at else None
            ),
            "cancel_confirmed_at": (
                job.cancel_confirmed_at.isoformat() if job.cancel_confirmed_at else None
            ),
            "cancel_confirmed_by": job.cancel_confirmed_by or None,
            "cancel_status": cancel_status(job),
            "failure": None if customer_view else sanitized_failure,
            "failure_summary": failure_summary,
            "input_request": scrub_value_for_read(
                build_input_request_of(job), scrub_ctx
            ),
            "checkpoint": scrub_value_for_read(
                _public_build_checkpoint(job), scrub_ctx
            ),
            **({"public_failure": scrubbed_pub_failure} if attr_on else {}),
            "retry_from": retry_from_val,
        },
        "events": events,
        "stage_outputs": stage_outputs,
        "scenarios": scenarios,
        "receipts": receipts,
        "runtime": runtime,
        "consumption": consumption,
        "cost": run_cost_detail(job, consumption=consumption),
        "usage_limit": (job.payload.get("metadata") or {}).get("usage_limit"),
        "adjustments": scrub_value_for_read(
            list((job.payload.get("metadata") or {}).get("adjustments") or []),
            scrub_ctx,
        ),
        "platform": platform,
        "credentials": {"detected_connectors": detected_connectors},
        "conversation": (
            serialize_conversation(
                conversation,
                events_after=events_after,
                audience=audience,
                scrub_ctx=scrub_ctx,
            )
            if conversation is not None
            else None
        ),
        "versioning": {
            **versioning_flags(job),
            "backfill": backfill_state(job),
        },
    }


def _scenario_status(reg: HostedHarnessScenario) -> str | None:
    """Derive a human-readable status for a scenario registration."""
    from simulate.services.run_results_v3_scoring import HARNESS_PASSED
    from simulate.utils.processing_outcomes import is_harness_verdict_withheld

    if not reg.call_execution_id:
        return "registered"
    receipt = (
        HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=reg.job_id, scenario_id=reg.id
        )
        .values_list("status", flat=True)
        .first()
    )
    if (
        receipt
        and str(receipt).strip().lower() in HARNESS_PASSED
        and reg.call_execution is not None
        and is_harness_verdict_withheld(reg.call_execution.call_metadata)
    ):
        return "inconclusive"
    return receipt or "running"


_CODE_READ_KEY_PURPOSE = "API key the agent's code reads"


def _source_inspection_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED", False))


def _credential_reuse_guard_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_CREDENTIAL_REUSE_GUARD_ENABLED", False))


def _key_requirement(name, *, required, status):
    from simulate.services.harness_credential_probes import CREDENTIAL_PURPOSES

    provider, purpose, missing = CREDENTIAL_PURPOSES.get(
        name,
        (
            None,
            _CODE_READ_KEY_PURPOSE,
            f"{name} is missing. Add it to connect and build.",
        ),
    )
    return {
        "environment_name": name,
        **({"provider": provider} if provider else {}),
        "purpose": purpose,
        "required": required,
        "status": status,
        **({"message": missing} if status == "missing" else {}),
    }


def _attach_requirement_source_files(
    requirements: list[dict[str, Any]],
    env_reads: Mapping[str, Sequence[tuple[str, int]]] | None,
) -> None:
    """Attach deduplicated relative source file paths (never values) to matching requirements."""
    if not env_reads:
        return
    for item in requirements:
        name = item.get("environment_name")
        if not isinstance(name, str) or not name:
            continue
        locs = env_reads.get(name)
        if not locs:
            continue
        files = list(dict.fromkeys(path for path, _line in locs if path))
        if files:
            item["source_files"] = files


class _SourceAnalysis(tuple):
    prebuild_gate: dict[str, Any] | None
    gate_required_envs: list[str]
    gate_optional_envs: list[str]
    gate_either_or_groups: list[list[str]]

    def __new__(
        cls,
        parts: tuple[list[str], list[str], int, list[str], list[str], list[str]],
        *,
        prebuild_gate: dict[str, Any] | None = None,
        gate_required_envs: Iterable[str] = (),
        gate_optional_envs: Iterable[str] = (),
        gate_either_or_groups: Iterable[Iterable[str]] = (),
    ):
        obj = super().__new__(cls, parts)
        obj.prebuild_gate = prebuild_gate
        obj.gate_required_envs = list(gate_required_envs)
        obj.gate_optional_envs = list(gate_optional_envs)
        obj.gate_either_or_groups = [list(grp) for grp in gate_either_or_groups]
        return obj


def _public_prebuild_gate(gate: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(gate, Mapping):
        return None
    return {
        "verdict": str(gate.get("verdict") or "warn"),
        "should_start_sandbox": bool(gate.get("should_start_sandbox", True)),
        "agent_found": bool(gate.get("agent_found")),
        "entrypoints": list(gate.get("entrypoints") or []),
        "framework": str(gate.get("framework") or "none"),
        "framework_version": gate.get("framework_version"),
        "secondary_frameworks": list(gate.get("secondary_frameworks") or []),
        "tools": list(gate.get("tools") or []),
        "tool_names": list(gate.get("tool_names") or []),
        "prompt": dict(gate.get("prompt") or {}),
        "env_vars": dict(gate.get("env_vars") or {}),
        "run_mode": str(gate.get("run_mode") or ""),
        "install_command": str(gate.get("install_command") or ""),
        "install_family": str(gate.get("install_family") or "none"),
        "start_command": str(gate.get("start_command") or ""),
        "confidence": dict(gate.get("confidence") or {}),
        "evidence": gate.get("evidence") or [],
        "suggested_subfolders": list(gate.get("suggested_subfolders") or []),
        "source_stats": dict(gate.get("source_stats") or {}),
        "estimated_compute_saved": dict(gate.get("estimated_compute_saved") or {}),
        "elapsed_ms": float(gate.get("elapsed_ms") or 0.0),
    }


_KNOWN_AGENT_SERVICE_API_KEYS = frozenset(
    {
        "ARCADE_API_KEY",
        "ARK_API_KEY",
        "ASSEMBLYAI_API_KEY",
        "BRAVE_API_KEY",
        "BROWSERBASE_API_KEY",
        "CEREBRAS_API_KEY",
        "CHUNKR_API_KEY",
        "COMPOSIO_API_KEY",
        "DASHSCOPE_API_KEY",
        "DAYTONA_API_KEY",
        "DEEPSEEK_API_KEY",
        "E2B_API_KEY",
        "EXA_API_KEY",
        "EXA_SEARCH_API_KEY",
        "FAL_API_KEY",
        "FIRECRAWL_API_KEY",
        "FIREWORKS_API_KEY",
        "GLADIA_API_KEY",
        "GOOGLE_GEMINI_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "HUGGINGFACE_API_KEY",
        "HUME_API_KEY",
        "JINA_API_KEY",
        "LANGCHAIN_API_KEY",
        "LANGSMITH_API_KEY",
        "LMNT_API_KEY",
        "MEM0_API_KEY",
        "MOONSHOT_API_KEY",
        "NEBIUS_API_KEY",
        "NIM_API_KEY",
        "NVIDIA_API_KEY",
        "OPENROUTER_API_KEY",
        "PERPLEXITY_API_KEY",
        "PINECONE_API_KEY",
        "PLAYHT_API_KEY",
        "QDRANT_API_KEY",
        "REPLICATE_API_KEY",
        "RIME_API_KEY",
        "SAMBANOVA_API_KEY",
        "SERPAPI_API_KEY",
        "SERPER_API_KEY",
        "SONIOX_API_KEY",
        "SPEECHMATICS_API_KEY",
        "TAVILY_API_KEY",
        "TOGETHER_API_KEY",
        "VOYAGE_API_KEY",
        "WEAVIATE_API_KEY",
        "XAI_API_KEY",
        "ZEP_API_KEY",
        "ZHIPUAI_API_KEY",
    }
)


# Model keys v1.68.0 did not know: it only warned when an agent's code read one.
_MODEL_KEYS_NEW_SINCE_1_68 = frozenset(
    {
        "CEREBRAS_API_KEY",
        "DEEPSEEK_API_KEY",
        "FIREWORKS_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "MOONSHOT_API_KEY",
        "OPENROUTER_API_KEY",
        "PERPLEXITY_API_KEY",
        "TOGETHER_API_KEY",
        "XAI_API_KEY",
    }
)


def _merge_required_env_detectors(
    *,
    source_required: AbstractSet[str],
    source_optional: AbstractSet[str],
    source_nullable: AbstractSet[str],
    scan_required: AbstractSet[str],
    gate_required: AbstractSet[str],
    gate_optional: AbstractSet[str],
    verifiable: AbstractSet[str],
    recognized_source_keys: AbstractSet[str],
    model_provider_keys: AbstractSet[str],
    family_aliases: AbstractSet[str],
) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    hard_source = source_required - source_nullable
    conditional_keys = ((source_optional | source_nullable) - hard_source) & verifiable
    effective_scan_required = scan_required - (conditional_keys - model_provider_keys)
    merged_required = (source_required & recognized_source_keys) | (
        effective_scan_required - family_aliases
    )
    strict_model_keys = (
        (hard_source & verifiable)
        | ((effective_scan_required - family_aliases) - conditional_keys)
    ) & model_provider_keys
    merged_optional = (
        (gate_required | gate_optional) - family_aliases
    ) - merged_required
    return (
        set(merged_required),
        set(merged_optional),
        set(conditional_keys),
        set(strict_model_keys),
        set(effective_scan_required),
    )


def _connector_credential_readiness(
    payload,
    detected_connectors=(),
    scanned_files=0,
    required_credential_files=(),
    source_api_keys=(),
    optional_source_api_keys=(),
    nullable_source_api_keys=(),
    *,
    values: Mapping[str, Any] | None = None,
    stored_secrets: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    scan_required_envs=(),
    scan_required_choices=(),
    gate_required_envs=(),
    gate_optional_envs=(),
    gate_either_or_groups=(),
):
    """Readiness report the create form renders: which target aliases are still missing.

    Same rule as the authoring gate (``missing_provider_credentials``), expressed as
    requirements so preflight can name them instead of refusing before the user knows. For
    ``auto`` only the families the source scan detected are required; the rest stay
    ``optional`` so a chat agent, or a repository the scan could not classify, is not shown a
    wall of credentials it may never need.
    """
    from simulate.serializers.harness_job import (
        CONNECTOR_ALIASES,
        complete_provider_families,
        missing_provider_credentials,
        present_provider_aliases,
    )

    agent = payload["agent"]
    connector = agent["connector"]
    remote = payload["source"]["kind"] == "remote"
    detected = [name for name in detected_connectors if name in CONNECTOR_ALIASES]
    missing = [] if remote else missing_provider_credentials(agent, detected)
    present = present_provider_aliases(agent)
    provided = present
    from simulate.services.harness_credential_probes import (
        MODEL_PROVIDER_API_KEYS,
        VALIDATED_API_KEYS,
    )

    family_aliases = {
        alias for aliases in CONNECTOR_ALIASES.values() for alias in aliases
    }
    verifiable = (VALIDATED_API_KEYS | MODEL_PROVIDER_API_KEYS) - family_aliases
    # Static code reads stay bounded to verifiable provider keys (avoiding noise from
    # heuristic regexes). How the code reads a verifiable key decides whether it is
    # required, over `scan_required_envs`, except a model key the scan requires (unless
    # another model key is already strictly required and the scan listed multiple
    # nullable selector alternatives); other scan names are always required.
    # Runner-reserved names are stripped so preflight never asks for platform keys.
    recognized_source_keys = verifiable | (
        _KNOWN_AGENT_SERVICE_API_KEYS - family_aliases
    )
    safe_source_keys = set(filter_user_environment_names(source_api_keys))
    safe_optional_keys = set(filter_user_environment_names(optional_source_api_keys))
    safe_nullable_keys = set(filter_user_environment_names(nullable_source_api_keys))
    safe_scan_raw = set(filter_user_environment_names(scan_required_envs))
    safe_gate_required = set(filter_user_environment_names(gate_required_envs))
    safe_gate_optional = set(filter_user_environment_names(gate_optional_envs))
    (
        merged_required,
        merged_gate_optional,
        conditional_keys,
        strict_model_keys,
        safe_scan_required,
    ) = _merge_required_env_detectors(
        source_required=safe_source_keys,
        source_optional=safe_optional_keys,
        source_nullable=safe_nullable_keys,
        scan_required=safe_scan_raw,
        gate_required=safe_gate_required,
        gate_optional=safe_gate_optional,
        verifiable=verifiable,
        recognized_source_keys=recognized_source_keys,
        model_provider_keys=MODEL_PROVIDER_API_KEYS,
        family_aliases=family_aliases,
    )
    safe_gate_choice_names = {
        name
        for grp in gate_either_or_groups
        for name in filter_user_environment_names(grp)
    } - family_aliases
    safe_scan_choices = user_env_choices(
        scan_required_choices,
        merged_required - conditional_keys,
    )
    file_aliases = (
        set()
        if remote
        else set(
            _required_files_for(
                payload,
                required_credential_files,
                values,
                stored_secrets=stored_secrets,
            )
        )
    )
    required_files = _required_credential_files(
        file_aliases,
        [
            *safe_source_keys,
            *safe_optional_keys,
            *nullable_source_api_keys,
            *safe_scan_required,
            *safe_gate_required,
            *safe_gate_optional,
            *safe_gate_choice_names,
            *(name for choice in safe_scan_choices for name in choice),
        ],
        provided,
    )
    missing.extend(sorted(required_files - present))
    required_api_keys = set() if remote else (merged_required - required_files)
    llm_options: list[str] = []
    other_choice_groups: list[list[str]] = []
    if not remote:
        for choice in safe_scan_choices:
            is_pure_model_choice = all(
                name in MODEL_PROVIDER_API_KEYS for name in choice
            )
            has_model_key = any(name in MODEL_PROVIDER_API_KEYS for name in choice)
            if is_pure_model_choice or (has_model_key and not strict_model_keys):
                continue
            filtered_choice = sorted(
                name
                for name in choice
                if name not in required_files
                and name not in file_aliases
                and name not in family_aliases
            )
            if len(filtered_choice) >= 2:
                other_choice_groups.append(filtered_choice)
                required_api_keys -= set(filtered_choice)
    if not remote and not strict_model_keys:
        scan_choice_names = {
            name
            for choice in safe_scan_choices
            if any(option in MODEL_PROVIDER_API_KEYS for option in choice)
            for name in choice
        }
        candidates = sorted(
            (scan_choice_names | (conditional_keys & MODEL_PROVIDER_API_KEYS))
            - required_files
            - file_aliases
            - family_aliases
        )
        if provided & MODEL_PROVIDER_API_KEYS and not provided.intersection(candidates):
            # Beside a given model key, newer ones only the code reads form no choice.
            candidates = [
                name
                for name in candidates
                if name not in _MODEL_KEYS_NEW_SINCE_1_68
                or name in scan_choice_names
                or name in safe_scan_required
            ]
        if len(candidates) > 1:
            llm_options = candidates
            required_api_keys -= set(llm_options)
    elif not remote:
        # A model key the code requires unconditionally (e.g. OPENAI_API_KEY in
        # voice/embedding helpers) already covers the agent's LLM. Keep a single
        # scan-named nullable model key required (e.g. a JS/TS plain process.env read
        # for a second required LLM), while treating multiple scan-listed nullable
        # alternatives as a multi-provider selector rather than simultaneous requirements.
        nullable_model = safe_nullable_keys & MODEL_PROVIDER_API_KEYS
        scan_named = nullable_model & safe_scan_required
        required_api_keys -= nullable_model - (
            scan_named if len(scan_named) == 1 else set()
        )
    if not remote and provided & MODEL_PROVIDER_API_KEYS:
        # With a model key given, one of these that only the code reads stays optional.
        newer_model_keys = (
            (required_api_keys & _MODEL_KEYS_NEW_SINCE_1_68)
            - provided
            - safe_scan_required
        )
        required_api_keys -= newer_model_keys
        merged_gate_optional |= newer_model_keys
    other_choice_names = {name for grp in other_choice_groups for name in grp}
    optional_extra = (
        set()
        if remote
        else (
            (merged_gate_optional | safe_gate_choice_names)
            - required_files
            - required_api_keys
        )
    )
    api_keys = (
        []
        if remote
        else sorted(
            required_api_keys
            | (conditional_keys - required_files)
            | set(llm_options)
            | other_choice_names
            | optional_extra
        )
    )
    unverifiable_api_keys = (
        []
        if remote or not _source_inspection_enabled()
        else sorted(
            safe_source_keys
            - verifiable
            - family_aliases
            - required_files
            - set(api_keys)
        )
    )
    llm_met = any(name in provided for name in llm_options)
    llm_alternatives = {name for name in llm_options if name not in provided}
    unsatisfied_other_groups = [
        grp for grp in other_choice_groups if not any(name in provided for name in grp)
    ]
    other_choice_alternatives = {
        name for grp in other_choice_groups for name in grp if name not in provided
    }
    api_missing = [
        name
        for name in api_keys
        if name not in provided
        and (
            (not llm_met and name in llm_options)
            or any(name in grp for grp in unsatisfied_other_groups)
            or (
                name in required_api_keys
                and name not in llm_options
                and name not in other_choice_names
            )
        )
    ]
    if connector == "auto":
        families = dict(CONNECTOR_ALIASES)
        # A complete family of any kind satisfies the run (see missing_provider_credentials),
        # so nothing else is required once one is present.
        required = (
            set() if remote or complete_provider_families(agent) else set(detected)
        )
    else:
        # ``get`` -- a phone target has no credential family, so it asks for nothing.
        families = {connector: CONNECTOR_ALIASES.get(connector, ())}
        required = set() if remote else {connector}

    def _status(name, alias):
        if alias in present:
            return "configured"
        return "missing" if name in required else "optional"

    requirements = [
        _key_requirement(alias, required=name in required, status=_status(name, alias))
        for name, aliases in families.items()
        for alias in aliases
    ]
    requirements.extend(
        {
            "id": f"credential-file:{alias}",
            "environment_name": alias,
            "provider": "Google Vertex AI",
            "purpose": "Agent service-account credential file",
            "kind": "file",
            "required": alias in required_files,
            "status": (
                "configured"
                if alias in present
                else ("missing" if alias in required_files else "optional")
            ),
        }
        for alias in sorted(file_aliases)
    )
    requirements.extend(
        _key_requirement(
            name,
            required=(
                name in provided
                if (name in llm_options or name in other_choice_names)
                else name in required_api_keys
            ),
            status=(
                "missing"
                if name in api_missing
                and name not in llm_alternatives
                and name not in other_choice_alternatives
                else ("configured" if name in provided else "optional")
            ),
        )
        for name in api_keys
    )
    requirements.extend(
        {
            "environment_name": name,
            "purpose": _CODE_READ_KEY_PURPOSE,
            "required": False,
            "status": "warn",
            "reason_code": "credential_unverifiable",
        }
        for name in unverifiable_api_keys
    )
    choices = []
    if connector == "auto" and len(required) > 1:
        choices.append(
            {
                "id": "target_provider",
                "purpose": "Target provider credentials",
                "satisfied": not missing,
                "options": [
                    list(aliases)
                    for name, aliases in CONNECTOR_ALIASES.items()
                    if name in required
                ],
            }
        )
    if llm_options:
        choices.append(
            {
                "id": "model_provider",
                "purpose": "Model provider API key",
                "satisfied": llm_met,
                "options": [[name] for name in llm_options],
            }
        )
    for idx, grp in enumerate(other_choice_groups, start=1):
        choices.append(
            {
                "id": f"env_choice_{idx}",
                "purpose": "Required environment choice",
                "satisfied": any(name in provided for name in grp),
                "options": [[name] for name in grp],
            }
        )
    multi_auto_connectors = connector == "auto" and len(required) > 1
    strict_connector_aliases = (
        set()
        if multi_auto_connectors
        else {alias for name in required for alias in CONNECTOR_ALIASES.get(name, ())}
    )
    auto_connector_aliases = (
        {alias for name in required for alias in CONNECTOR_ALIASES.get(name, ())}
        if multi_auto_connectors
        else set()
    )
    choice_member_set = set(llm_options) | other_choice_names | auto_connector_aliases
    all_required_prompt = sorted(
        (required_api_keys - choice_member_set)
        | required_files
        | strict_connector_aliases
    )
    missing_required_prompt = sorted(
        name for name in all_required_prompt if name not in provided
    )
    either_or_prompt: list[list[str]] = []
    if llm_options:
        either_or_prompt.append(list(llm_options))
    either_or_prompt.extend(other_choice_groups)
    unsatisfied_prompt_groups = [
        grp for grp in either_or_prompt if not any(name in provided for name in grp)
    ]
    if multi_auto_connectors and auto_connector_aliases:
        unsatisfied_prompt_groups.append(sorted(auto_connector_aliases))
    all_optional_prompt = sorted(
        ((conditional_keys - required_files) | optional_extra | safe_optional_keys)
        - set(all_required_prompt)
        - choice_member_set
    )
    missing_env_prompt = {
        "required": missing_required_prompt,
        "either_or_groups": unsatisfied_prompt_groups,
        "optional": [name for name in all_optional_prompt if name not in provided],
        "all_required": all_required_prompt,
        "all_optional": all_optional_prompt,
    }
    result = {
        "missing": [*missing, *api_missing],
        "required_files": sorted(required_files),
        "missing_env_prompt": missing_env_prompt,
        "report": {
            "scanned_files": scanned_files,
            "detected_connectors": detected if connector == "auto" else [connector],
            "requirements": requirements,
            "credential_choices": choices,
        },
    }
    if unverifiable_api_keys:
        result["unverifiable"] = unverifiable_api_keys
    return result


def _acquire_preflight_source_archive(
    organization, payload, workspace_id=None
) -> bytes:
    from simulate.services.hosted_harness_gateway import HostedSourceAcquirer

    probe = HostedHarnessJob(
        organization=organization, workspace_id=workspace_id, payload=payload
    )
    archive, _commit = HostedSourceAcquirer().acquire(probe)
    return archive


def _analyze_source_archive(
    archive: bytes, payload: Mapping[str, Any]
) -> _SourceAnalysis:
    from simulate.services.hosted_harness_gateway import (
        detect_source_api_key_reads,
        detect_source_credentials,
        detect_source_prebuild_gate,
    )

    metadata = payload.get("metadata") or {}
    subfolder = payload["source"].get("subfolder") or metadata.get("agent_subfolder")
    overrides = {
        key: value
        for key, value in (
            ("entrypoint", metadata.get("agent_entry")),
            ("framework", metadata.get("agent_framework")),
            ("install_command", metadata.get("install_command")),
            ("start_command", metadata.get("start_command")),
        )
        if value
    }
    gate = detect_source_prebuild_gate(
        archive,
        subfolder=subfolder,
        entry=_picked_entry_text(payload) or None,
        overrides=overrides or None,
    )
    detected, required_files, scanned = detect_source_credentials(
        archive, subfolder=subfolder
    )
    api_keys, optional_api_keys, nullable_api_keys = detect_source_api_key_reads(
        archive, subfolder=subfolder, entry=_picked_entry_text(payload)
    )
    gate_stats = gate.get("source_stats") or {}
    scanned = max(scanned, int(gate_stats.get("total_files") or 0))
    gate_env = gate.get("env_vars") or {}
    gate_req = list(gate_env.get("required") or [])
    gate_opt = list(gate_env.get("optional") or [])
    gate_groups = [
        list(grp) for grp in (gate_env.get("either_or_groups") or []) if len(grp) >= 2
    ]
    if payload["agent"]["connector"] != "auto":
        detected = []
    return _SourceAnalysis(
        (
            detected,
            required_files,
            scanned,
            api_keys,
            optional_api_keys,
            nullable_api_keys,
        ),
        prebuild_gate=gate,
        gate_required_envs=gate_req,
        gate_optional_envs=gate_opt,
        gate_either_or_groups=gate_groups,
    )


def _preflight_source_connectors(
    organization, payload, workspace_id=None, *, refuse_blocked: bool = False
):
    """Scan the submitted source the same way authoring will, so preflight asks for the
    credential family the agent actually uses instead of every family."""
    # Remote/provider/website targets have no source tree to acquire. Provider metadata
    # is checked through its authenticated target lookup below, not by invoking
    # the repository source scanner with a synthetic source.
    if payload["source"]["kind"] in {"remote", "provider", "website"}:
        return _SourceAnalysis(([], [], 0, [], [], []))
    archive = _acquire_preflight_source_archive(organization, payload, workspace_id)
    if refuse_blocked and _source_inspection_enabled():
        from simulate.services.harness_source_inspection import (
            blocker_error,
            inspect_source,
        )

        blocker = inspect_source(
            archive,
            subfolder=payload["source"].get("subfolder"),
            entry=_picked_entry_text(payload),
        ).first_blocker
        if blocker is not None:
            raise blocker_error(blocker)
    return _analyze_source_archive(archive, payload)


def scan_parts(
    analysis,
) -> tuple[list[str], list[str], int, list[str], list[str], list[str]]:
    """A source scan as (connectors, required files, files scanned, required API keys,
    optional API keys, nullable required API keys); an older, shorter scan has none
    of the later parts."""
    (
        detected,
        required_files,
        scanned,
        api_keys,
        optional_api_keys,
        nullable_api_keys,
    ) = (
        [*analysis[:1], [], analysis[1], [], [], []]
        if len(analysis) == 2
        else [*analysis, [], [], [], []][:6]
    )
    return (
        list(detected),
        list(required_files),
        scanned,
        list(api_keys),
        list(optional_api_keys),
        list(nullable_api_keys),
    )


_VERTEX_OFF = frozenset({"0", "false", "no", "off"})


def _stored_secrets_for(runtime: Any) -> Callable[[], Mapping[str, Any]] | None:
    """Deferred reader for a connected version's vault, called only if ADC gating needs it."""
    if runtime is None or runtime.agent_version_id is None:
        return None
    version_id = runtime.agent_version_id

    def _load() -> Mapping[str, Any]:
        from simulate.services.harness_agent_versions import stored_version_values

        return stored_version_values(version_id)

    return _load


def _required_files_for(
    payload: Mapping[str, Any],
    required_files: Iterable[str],
    values: Mapping[str, Any] | None = None,
    *,
    stored_secrets: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
) -> list[str]:
    """The scan's credential files, less Google ADC when GOOGLE_GENAI_USE_VERTEXAI is off."""
    from simulate.services.hosted_harness_gateway import TARGET_GOOGLE_ADC_ALIAS

    files = list(required_files)
    if TARGET_GOOGLE_ADC_ALIAS not in files:
        return files
    vault_secrets = stored_secrets() if callable(stored_secrets) else stored_secrets
    # Precedence matches launch/version preflight: vault < request credential_values.
    configured_secrets = {
        **(vault_secrets or {}),
        **(payload.get("credential_values") or {} if values is None else values),
    }
    raw_vertex = configured_secrets.get("GOOGLE_GENAI_USE_VERTEXAI")
    vertex = str(raw_vertex).strip().lower() if raw_vertex is not None else None
    if vertex in _VERTEX_OFF:
        return [f for f in files if f != TARGET_GOOGLE_ADC_ALIAS]
    return files


def _required_credential_files(file_aliases, source_api_keys, carried) -> set[str]:
    """The scanned credential files a run must upload.

    Heuristic (shortcut): waive the Vertex ADC file when the run carries a
    model-provider key its code reads (required or optional). Multi-provider
    repos commonly read fallback keys via nullable ``os.getenv`` alongside
    Vertex and run on whichever provider is configured; a Vertex-primary repo
    that also reads another provider's key (e.g. for embeddings) will pass
    preflight under this waiver and fail at runtime if only that key is given.
    """
    from simulate.services.harness_credential_probes import LLM_API_KEYS
    from simulate.services.hosted_harness_gateway import TARGET_GOOGLE_ADC_ALIAS

    detected_keys = {str(name).upper() for name in source_api_keys}
    carried_keys = {str(name).upper() for name in carried}
    if LLM_API_KEYS & detected_keys & carried_keys:
        return set(file_aliases) - {TARGET_GOOGLE_ADC_ALIAS}
    return set(file_aliases)


def _validate_required_credential_files(
    organization,
    payload,
    workspace_id=None,
    available_names=(),
    *,
    values: Mapping[str, Any] | None = None,
    stored_secrets: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    refuse_blocked: bool = False,
):
    """Refuse a launch whose source explicitly requires an absent credential file:
    one neither its refs nor ``available_names`` (a connected version's) hold."""
    from simulate.services.hosted_harness import HostedHarnessError

    analysis = _preflight_source_connectors(
        organization, payload, workspace_id, refuse_blocked=refuse_blocked
    )
    (
        _,
        file_aliases,
        _,
        api_keys,
        optional_api_keys,
        nullable_api_keys,
    ) = scan_parts(analysis)
    present = {
        str(alias).upper()
        for alias in (*(payload["agent"].get("secret_refs") or {}), *available_names)
    }
    carried = present
    scan_required, scan_choices = _scan_required_env_spec(
        organization, payload, workspace_id=workspace_id
    )
    required = _required_credential_files(
        file_aliases,
        [
            *api_keys,
            *optional_api_keys,
            *nullable_api_keys,
            *scan_required,
            *(name for choice in scan_choices for name in choice),
        ],
        carried,
    )
    required = set(
        _required_files_for(payload, required, values, stored_secrets=stored_secrets)
    )
    missing = sorted(required - present)
    if missing:
        raise HostedHarnessError(
            "credential_file_required",
            (
                "agent source requires a Google Vertex credential file; upload "
                "GOOGLE_APPLICATION_CREDENTIALS JSON before starting the run"
            ),
            status_code=422,
        )
    return analysis


def _preflight_credential_probe(secret_payload) -> list[dict[str, Any]]:
    """Exercise every credential the form submitted against its provider, live.

    Values arrive only through the write-only ``credential_values`` preflight field; a
    LiveKit URL entered as public config counts toward that family. Nothing is stored.
    """
    if secret_payload["source"]["kind"] == "remote":
        return []
    submitted_secrets = secret_payload.get("credential_values") or {}
    secret_values = {
        str(alias).upper(): str(secret_value)
        for alias, secret_value in submitted_secrets.items()
    }
    return [
        result.as_dict()
        for result in credential_probe_results(secret_payload["agent"], secret_values)
    ]


_TARGET_PROBE_CONFIG_FIELDS: dict[str, str] = {
    "vapi_target": "assistant_id",
    "retell_target": "agent_id",
    "retell_chat_target": "agent_id",
    "livekit_target": "agent_name",
    "livekit_routing": "phone_number",
}


def probe_result_config_field(provider: str) -> str | None:
    """The agent config field verified by a target/routing probe provider, if any."""
    return _TARGET_PROBE_CONFIG_FIELDS.get(provider)


def _target_probe_spec(
    agent: Mapping[str, Any],
    *,
    require_mode: bool = True,
) -> tuple[str, str, str, frozenset[str]] | None:
    """Canonical connector-to-target probe mapping shared by preflight and build resume.

    Returns ``(connector, target_kind, target_field, relevant_aliases)`` or ``None``.
    """
    connector = str(agent.get("connector") or "").strip().lower()
    mode = str(agent.get("mode") or "").strip().lower()
    if connector in {"vapi", "retell", "retell_chat"}:
        allowed_modes = {"connect_only", "provider_import"}
        if mode not in allowed_modes and (require_mode or bool(mode)):
            return None
        target_field = "assistant_id" if connector == "vapi" else "agent_id"
        alias = "VAPI_API_KEY" if connector == "vapi" else "RETELL_API_KEY"
        return connector, "provider_target", target_field, frozenset({alias})
    if connector == "livekit":
        if mode != "connect_only" and (require_mode or bool(mode)):
            return None
        return (
            connector,
            "provider_target",
            "agent_name",
            frozenset({"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"}),
        )
    if connector == "phone":
        if mode != "connect_only" and (require_mode or bool(mode)):
            return None
        return (
            connector,
            "phone_routing",
            "phone_number",
            frozenset(
                {
                    "LIVEKIT_URL",
                    "LIVEKIT_API_KEY",
                    "LIVEKIT_API_SECRET",
                    "LIVEKIT_AGENT_NAME",
                }
            ),
        )
    return None


def credential_probe_results(
    agent: Mapping[str, Any],
    secret_values: Mapping[str, str],
    *,
    require_mode: bool = True,
    touched_aliases: set[str] | None = None,
    touched_config_keys: set[str] | None = None,
) -> list[ProbeResult]:
    """Every live check of an agent's credentials and target: each key against its
    provider, the provider agent it names, and for a phone agent the trunk's routing
    of a call from the platform's own number.

    When ``touched_aliases`` or ``touched_config_keys`` is provided (build resume),
    runs only the provider and target/routing probes affected by the touched inputs.
    """
    from simulate.services.harness_credential_probes import (
        PROVIDER_PROBES,
        probe_all,
        probe_livekit_phone_routing,
        probe_provider_target,
        probed_names,
    )
    from simulate.services.phone_telephony import platform_phone_telephony

    normalized_secrets = {
        str(alias).upper(): str(secret_value)
        for alias, secret_value in secret_values.items()
    }
    config = agent.get("config") or {}
    livekit_url = config.get("livekit_url") or config.get("LIVEKIT_URL")
    if livekit_url and not normalized_secrets.get("LIVEKIT_URL", "").strip():
        normalized_secrets["LIVEKIT_URL"] = str(livekit_url)

    scoped = touched_aliases is not None or touched_config_keys is not None
    upper_touched = {str(alias).upper() for alias in (touched_aliases or set())}
    touched_cfg = set(touched_config_keys or set())
    if "livekit_url" in touched_cfg or "LIVEKIT_URL" in touched_cfg:
        upper_touched.add("LIVEKIT_URL")

    results: list[ProbeResult] = []
    if not scoped:
        results.extend(probe_all(normalized_secrets))
    elif upper_touched:
        for res in probe_all(normalized_secrets):
            provider_aliases = set(res.aliases)
            if res.provider in PROVIDER_PROBES:
                provider_aliases |= set(probed_names(res.provider))
            if provider_aliases & upper_touched:
                results.append(res)

    spec = _target_probe_spec(agent, require_mode=require_mode)
    if spec is not None:
        connector, target_kind, target_field, relevant_aliases = spec
        should_probe_target = (
            not scoped
            or target_field in touched_cfg
            or bool(upper_touched & relevant_aliases)
        )
        if should_probe_target:
            if target_kind == "provider_target":
                target = probe_provider_target(
                    connector,
                    str(config.get(target_field) or ""),
                    normalized_secrets,
                )
            else:
                target = probe_livekit_phone_routing(
                    str(config.get("phone_number") or ""),
                    normalized_secrets,
                    platform_phone_telephony().get("SIP_OUTBOUND_FROM_NUMBER", ""),
                )
            if target is not None:
                results.append(target)
    return results


_SOURCE_FIX_HINTS = {
    "github_repository_invalid": (
        "Use the owner/repository form, for example acme/support-agent"
    ),
    "github_ref_invalid": "Use a branch, tag or commit SHA for ref",
    "github_ref_not_found": "Use a branch, tag or commit SHA the repository has",
    "github_repository_not_found": (
        "Check the owner/repository spelling; for a private repository, choose "
        "Private and install the GitHub App on it"
    ),
    "github_clone_failed": (
        "Check the repository exists and, for a private repository, that the "
        "GitHub App is installed on it"
    ),
    "github_installation_token_failed": (
        "Reinstall the GitHub App on this repository and retry"
    ),
    "github_installation_token_missing": (
        "Reinstall the GitHub App on this repository and retry"
    ),
    "github_commit_mismatch": "Use a commit SHA that exists on the selected ref",
    "archive_artifact_missing": "Upload the project folder again, then retry",
    "archive_source_not_found": "Upload the project folder again, then retry",
    "source_archive_too_large": (
        "Remove dependencies, build output and recordings from the upload"
    ),
}

_GITHUB_SOURCE_FIX_HINTS = {
    "source_archive_too_large": (
        "Upload only the agent's folder as an archive instead of connecting"
        " the full repository"
    ),
}


def _check(
    check_id,
    label,
    status,
    detail,
    *,
    missing=(),
    fix=None,
    reason_code="",
    attribution=None,
    evidence=None,
):
    item = {
        "id": check_id,
        "label": label,
        "status": status,
        "detail": detail,
        "missing": list(missing),
        "fix": fix,
    }
    if reason_code:
        item["reason_code"] = reason_code
    if attribution is not None:
        item["attribution"] = attribution
    if evidence:
        item["evidence"] = [{"path": path, "line": line} for path, line in evidence]
    return item


def _probe_check(
    check_id,
    label,
    results,
    skipped_detail,
    fix_template,
    *,
    allow_transient_warn: bool = False,
):
    if not results:
        return _check(check_id, label, "skipped", skipped_detail)
    failed = [item for item in results if not item.get("ok")]
    if not failed:
        detail = "; ".join(str(item.get("message") or "") for item in results)
        return _check(check_id, label, "passed", detail)
    aliases = sorted({alias for item in failed for alias in item.get("aliases") or []})
    # A key the provider could not tell from a bad one is not missing; the report names it as unverified.
    refused = sorted(
        {
            alias
            for item in failed
            if not item.get("unverified")
            for alias in item.get("aliases") or []
        }
    )
    non_retryable = [item for item in failed if not item.get("retryable")]
    ordered_failed = non_retryable or failed
    reason_code = next(
        (
            str(item.get("reason_code") or "")
            for item in ordered_failed
            if item.get("reason_code")
        ),
        "",
    )
    if not reason_code and not non_retryable:
        reason_code = "unreachable"
    transient_only = allow_transient_warn and all(
        (item.get("retryable") or item.get("unverified")) and not item.get("rejected")
        for item in failed
    )
    return _check(
        check_id,
        label,
        "warn" if transient_only else "failed",
        "; ".join(str(item.get("message") or "") for item in failed),
        missing=refused,
        fix=fix_template.format(aliases=", ".join(aliases)),
        reason_code=reason_code,
    )


def _dialer_check(connector):
    """Whether the platform can dial a phone target, which only it can supply.

    The customer provides no LiveKit or SIP credential for this lane, so an absent dialer is a
    deployment fault rather than something they can fix by filling the form in. Naming it here
    keeps a run that could only ever fail to dial out of the queue.
    """
    from simulate.services.hosted_harness_gateway import platform_dialer_status

    if connector != "phone":
        return _check(
            "platform_dialer",
            "Outbound dialer",
            "skipped",
            "only a phone target is dialled by the platform",
        )
    status = platform_dialer_status()
    if status["available"]:
        return _check(
            "platform_dialer",
            "Outbound dialer",
            "passed",
            "the platform outbound dialer is configured",
        )
    return _check(
        "platform_dialer",
        "Outbound dialer",
        "failed",
        "the platform outbound dialer is not configured on this deployment",
        missing=status["missing"],
        fix=(
            "Contact your Future AGI administrator: phone targets need the "
            "platform SIP trunk and simulator LiveKit credentials configured"
        ),
    )


def _is_low_confidence_gate(gate: Mapping[str, Any]) -> bool:
    agent_conf = str(gate.get("agent_confidence") or "").strip().lower()
    if agent_conf == "low":
        return True
    conf = gate.get("confidence")
    if isinstance(conf, Mapping):
        return str(conf.get("overall") or "").strip().lower() == "low"
    if isinstance(conf, str):
        return conf.strip().lower() == "low"
    return False


def _partition_prebuild_gate_blocks(
    prebuild_gate: Mapping[str, Any] | None,
    *,
    picked_entry: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(prebuild_gate, Mapping) or not prebuild_gate.get(
        "archive_inspected"
    ):
        return [], []
    bypass_no_agent = (
        bool(picked_entry)
        or bool(prebuild_gate.get("picked_entry_exists"))
        or _is_low_confidence_gate(prebuild_gate)
    )
    effective: list[dict[str, Any]] = []
    bypassed: list[dict[str, Any]] = []
    for item in prebuild_gate.get("blocks") or ():
        if not isinstance(item, Mapping):
            continue
        entry_dict = dict(item)
        if bypass_no_agent and str(entry_dict.get("code") or "") == "no_agent":
            bypassed.append(entry_dict)
            continue
        effective.append(entry_dict)
    return effective, bypassed


def _preflight_checks(
    source_kind,
    source_error,
    scanned_files,
    missing,
    required_files,
    probe,
    connector="",
    credential_choices=(),
    unverifiable_keys=(),
    prebuild_gate: Mapping[str, Any] | None = None,
    *,
    block_missing_credentials: bool = False,
    picked_entry: str = "",
):
    from simulate.services.agent_version_steps import format_missing_credentials

    checks = []
    if source_kind in {"remote", "provider", "website"}:
        checks.append(
            _check(
                "source",
                "Source reachable",
                "skipped",
                f"{source_kind} targets have no source tree to read",
            )
        )
    elif source_error is not None:
        fix = (
            _GITHUB_SOURCE_FIX_HINTS.get(source_error.code)
            if source_kind == "github"
            else None
        ) or _SOURCE_FIX_HINTS.get(source_error.code, source_error.message)
        checks.append(
            _check(
                "source",
                "Source reachable",
                "failed",
                source_error.message,
                fix=fix,
            )
        )
    else:
        checks.append(
            _check(
                "source",
                "Source reachable",
                "passed",
                f"{scanned_files} files scanned",
            )
        )
    file_aliases = set(required_files)
    files_missing = [alias for alias in missing if alias in file_aliases]
    creds_missing = [alias for alias in missing if alias not in file_aliases]
    if source_kind == "remote":
        checks.append(
            _check(
                "credentials_present",
                "Target credentials",
                "skipped",
                "remote targets own their credentials",
            )
        )
    elif creds_missing:
        formatted = format_missing_credentials(creds_missing, credential_choices)
        has_choice = formatted != creds_missing
        if has_choice and len(formatted) == 1:
            detail = f"Provide {formatted[0]}"
        elif has_choice:
            detail = "Missing required credentials: " + ", ".join(formatted)
        else:
            detail = f"{len(creds_missing)} required credential(s) not provided"
        checks.append(
            _check(
                "credentials_present",
                "Target credentials",
                "failed" if block_missing_credentials else "warn",
                detail,
                missing=creds_missing,
                fix="Add " + ", ".join(formatted) + " under target credentials",
                reason_code="missing_env_values",
            )
        )
    else:
        checks.append(
            _check(
                "credentials_present",
                "Target credentials",
                "passed",
                "every required credential is referenced",
            )
        )
    if not required_files:
        checks.append(
            _check(
                "credential_files",
                "Credential files",
                "skipped",
                "the source does not require a credential file",
            )
        )
    elif files_missing:
        checks.append(
            _check(
                "credential_files",
                "Credential files",
                "failed",
                "the source requires a credential file that has not been uploaded",
                missing=files_missing,
                fix="Upload the JSON credential file for " + ", ".join(files_missing),
                reason_code="missing_credential_files",
            )
        )
    else:
        checks.append(
            _check(
                "credential_files",
                "Credential files",
                "passed",
                "required credential files are uploaded",
            )
        )
    target_probes = []
    routing_probes = []
    key_probes = []
    for item in probe:
        provider = str(item.get("provider") or "")
        if provider.endswith("_target"):
            target_probes.append(item)
        elif provider == "livekit_routing":
            routing_probes.append(item)
        else:
            key_probes.append(item)
    checks.append(
        _probe_check(
            "credentials_valid",
            "Credentials accepted by provider",
            key_probes,
            "no credential values were submitted to verify",
            "Replace {aliases} with a value the provider accepts",
            allow_transient_warn=not block_missing_credentials,
        )
    )
    checks.append(
        _probe_check(
            "provider_target",
            "Provider agent reachable",
            target_probes,
            "no hosted provider agent to look up",
            "Check the agent ID belongs to the account behind {aliases}",
        )
    )
    if routing_probes:
        checks.append(
            _probe_check(
                "phone_routing",
                "Phone number reaches the agent",
                routing_probes,
                "",
                "Fix the number, trunk or dispatch rule named above on your LiveKit project",
            )
        )
    if unverifiable_keys:
        checks.append(
            _check(
                "credentials_unverifiable",
                "Unverifiable credentials",
                "warn",
                "Cannot verify "
                + ", ".join(unverifiable_keys)
                + " against a provider before building.",
                reason_code="credential_unverifiable",
            )
        )
    checks.append(_dialer_check(connector))
    if isinstance(prebuild_gate, Mapping) and prebuild_gate.get("archive_inspected"):
        effective_blocks, bypassed_blocks = _partition_prebuild_gate_blocks(
            prebuild_gate, picked_entry=picked_entry
        )
        gate_verdict = str(prebuild_gate.get("verdict") or "warn")
        if effective_blocks:
            first = effective_blocks[0]
            checks.append(
                _check(
                    "prebuild_gate",
                    "Pre-build static check",
                    "failed",
                    str(first.get("message") or "Source cannot be built as an agent"),
                    fix=str(
                        first.get("fix_suggestion") or "Select a valid agent source."
                    ),
                    reason_code=str(first.get("code") or "prebuild_blocked"),
                )
            )
        elif gate_verdict == "warn" or bypassed_blocks:
            first = ((prebuild_gate.get("warnings") or []) or bypassed_blocks or [{}])[
                0
            ]
            checks.append(
                _check(
                    "prebuild_gate",
                    "Pre-build static check",
                    "warn",
                    str(
                        first.get("message")
                        or "Review detected configuration before building"
                    ),
                    fix=str(
                        first.get("fix_suggestion")
                        or "Review detected configuration before building."
                    ),
                    reason_code=str(first.get("code") or "prebuild_warning"),
                )
            )
        else:
            checks.append(
                _check(
                    "prebuild_gate",
                    "Pre-build static check",
                    "passed",
                    "Source passed pre-build static checks",
                )
            )
    return checks


def _resolve_preflight_verdict(
    checks: Sequence[Mapping[str, Any]],
    probe: Sequence[Mapping[str, Any]],
    source_error: Any,
    prebuild_gate: Mapping[str, Any] | None,
    rejected: Sequence[str],
    missing_env_prompt: Mapping[str, Any] | None,
    *,
    picked_entry: str = "",
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    info_notes: list[dict[str, Any]] = []
    seen_blocks: set[str] = set()
    seen_warnings: set[str] = set()
    seen_info: set[str] = set()

    def add_issue(target, seen, code, message, fix_suggestion, evidence=()):
        key = str(code or message)
        if key in seen:
            return
        seen.add(key)
        target.append(
            {
                "code": str(code or "issue"),
                "message": str(message or ""),
                "fix_suggestion": str(
                    fix_suggestion or "Review detected configuration before building."
                ),
                "evidence": list(evidence)
                if isinstance(evidence, (list, tuple))
                else ([evidence] if evidence else []),
            }
        )

    if source_error is not None:
        add_issue(
            blocks,
            seen_blocks,
            getattr(source_error, "code", "source_error"),
            getattr(source_error, "message", "Source could not be accessed."),
            _SOURCE_FIX_HINTS.get(
                getattr(source_error, "code", ""),
                getattr(source_error, "message", "Verify the source and retry."),
            ),
        )

    effective_gate_blocks, bypassed_gate_blocks = _partition_prebuild_gate_blocks(
        prebuild_gate, picked_entry=picked_entry
    )
    if isinstance(prebuild_gate, Mapping) and prebuild_gate.get("archive_inspected"):
        for item in effective_gate_blocks:
            add_issue(
                blocks,
                seen_blocks,
                item.get("code") or "prebuild_blocked",
                item.get("message") or "Source cannot be built as an agent.",
                item.get("fix_suggestion")
                or "Select a valid agent repository or subfolder.",
                item.get("evidence") or [],
            )
        for item in bypassed_gate_blocks:
            add_issue(
                warnings,
                seen_warnings,
                item.get("code") or "prebuild_warning",
                item.get("message") or "Review detected configuration before building.",
                item.get("fix_suggestion")
                or "Review detected configuration before building.",
                item.get("evidence") or [],
            )
        for item in prebuild_gate.get("warnings") or []:
            if isinstance(item, Mapping):
                add_issue(
                    warnings,
                    seen_warnings,
                    item.get("code") or "prebuild_warning",
                    item.get("message")
                    or "Review detected configuration before building.",
                    item.get("fix_suggestion")
                    or "Review detected configuration before building.",
                    item.get("evidence") or [],
                )
        for item in prebuild_gate.get("info_notes") or []:
            if isinstance(item, Mapping):
                if item.get("code") == "missing_env_values":
                    continue
                add_issue(
                    info_notes,
                    seen_info,
                    item.get("code") or "info",
                    item.get("message") or "",
                    item.get("fix_suggestion") or "",
                    item.get("evidence") or [],
                )

    rejected_list = sorted({str(name) for name in (rejected or []) if str(name)})
    rejected_set = set(rejected_list)
    if rejected_list:
        add_issue(
            blocks,
            seen_blocks,
            "credentials_rejected",
            f"Provider rejected credentials: {', '.join(rejected_list)}.",
            "Replace the rejected API key(s) with valid values and run preflight again.",
            rejected_list,
        )

    failed_key_probes = [
        item
        for item in (probe or ())
        if isinstance(item, Mapping) and is_key_probe(item) and not item.get("ok")
    ]
    all_failed_key_probes_rejected = (
        bool(rejected_list)
        and bool(failed_key_probes)
        and all(
            bool(item.get("rejected"))
            and bool(item.get("aliases"))
            and all(str(alias) in rejected_set for alias in (item.get("aliases") or ()))
            for item in failed_key_probes
        )
    )

    for probe_item in probe or ():
        if (
            isinstance(probe_item, Mapping)
            and is_key_probe(probe_item)
            and not probe_item.get("ok")
            and not probe_item.get("rejected")
            and (probe_item.get("retryable") or probe_item.get("unverified"))
        ):
            aliases = [str(a) for a in (probe_item.get("aliases") or []) if str(a)]
            add_issue(
                warnings,
                seen_warnings,
                "credentials_unverified",
                str(
                    probe_item.get("message")
                    or f"Could not verify {', '.join(aliases)} with the provider."
                ),
                "Retry verification or proceed if you have confirmed the key is valid.",
                aliases,
            )

    creds_check_blocking = any(
        str(check.get("id") or "") == "credentials_present"
        and check.get("status") in ("failed", "block")
        for check in (checks or ())
    )
    prompt_data = missing_env_prompt if isinstance(missing_env_prompt, Mapping) else {}
    missing_req = list(prompt_data.get("required") or [])
    unsat_groups = list(prompt_data.get("either_or_groups") or [])
    if not creds_check_blocking and (missing_req or unsat_groups):
        parts = list(missing_req[:4])
        for grp in unsat_groups[:2]:
            parts.append(" or ".join(str(k) for k in grp))
        add_issue(
            warnings,
            seen_warnings,
            "missing_env_values",
            f"Provide environment variable values before starting a build: {', '.join(parts)} (non-blocking at preflight).",
            "Add the missing environment values (or paste a .env block) below before building.",
            parts,
        )

    for check in checks or ():
        cid = str(check.get("id") or "")
        check_status = check.get("status")
        if check_status in ("warn", "warning"):
            add_issue(
                warnings,
                seen_warnings,
                check.get("reason_code") or cid or "preflight_warning",
                check.get("detail") or check.get("label") or "Preflight check warning.",
                check.get("fix") or "Review detected configuration before building.",
                check.get("missing") or [],
            )
            continue
        if check_status not in ("failed", "block"):
            continue
        if cid == "source" and source_error is not None:
            continue
        if cid == "prebuild_gate" and effective_gate_blocks:
            continue
        if cid == "credentials_valid" and all_failed_key_probes_rejected:
            continue
        if cid == "connected_agent_keys" and rejected_list:
            check_missing = [str(m) for m in (check.get("missing") or ()) if str(m)]
            if not check_missing or all(m in rejected_set for m in check_missing):
                continue
        add_issue(
            blocks,
            seen_blocks,
            check.get("reason_code") or cid or "preflight_failed",
            check.get("detail") or check.get("label") or "Preflight check failed.",
            check.get("fix") or "Resolve the blocking check before building.",
            check.get("missing") or [],
        )

    if blocks:
        verdict = "block"
    elif warnings:
        verdict = "warn"
    else:
        verdict = "pass"
    return verdict, warnings, blocks, info_notes


def is_key_probe(item: Mapping[str, Any]) -> bool:
    """A probe of a provider key, not of an agent lookup or phone routing."""
    provider = str(item.get("provider") or "")
    return not provider.endswith("_target") and provider != "livekit_routing"


def _check_connected_agent_keys(
    runtime: HarnessAgentVersionRuntime | None,
    checks: list[dict[str, Any]],
    *,
    overridden_names: Iterable[str] = (),
) -> list[str]:
    from simulate.services.harness_agent_versions import stored_rejections

    overridden = {str(name).upper() for name in overridden_names}
    rejected = [
        name for name in stored_rejections(runtime) if name.upper() not in overridden
    ]
    if rejected:
        checks.append(
            _check(
                "connected_agent_keys",
                "Connected agent's keys",
                "failed",
                "the provider rejected "
                + ", ".join(rejected)
                + " stored on the connected agent",
                missing=rejected,
                fix="Paste new values; they are saved to the agent as a new version",
            )
        )
    return rejected


def _rejected_names(
    probe: Sequence[Mapping[str, Any]], *more: Iterable[str]
) -> list[str]:
    return sorted(
        {
            str(alias)
            for item in probe
            if item.get("rejected")
            for alias in item.get("aliases") or []
        }.union(*more)
    )


def _normalize_scan_subfolder(value: Any) -> str:
    folder = str(value or "").strip().removeprefix("./").strip("/")
    return "" if folder == "." else folder


def _scan_required_env_spec(
    organization, payload: Mapping[str, Any], workspace_id=None
) -> tuple[list[str], list[list[str]]]:
    """The latest matching completed AgentScan's required env names and choices."""
    source = payload.get("source") or {}
    kind = str(source.get("kind") or "").strip().lower()
    if kind not in {"github", "archive"}:
        return [], []
    org_id = getattr(organization, "id", None)
    if not org_id:
        return [], []
    wanted_commit = str(source.get("commit_sha") or "").strip().lower()
    wanted_ref = str(source.get("ref") or "").strip()
    wanted_subfolder = _normalize_scan_subfolder(source.get("subfolder"))
    wanted_entry = _normalize_scan_subfolder(
        (payload.get("metadata") or {}).get("agent_entry")
        or ((payload.get("agent") or {}).get("config") or {}).get("entry")
        or source.get("entry")
    )
    try:
        qs = AgentScan.no_workspace_objects.filter(
            organization_id=org_id,
            status=AgentScan.Status.FOUND,
        )
        if workspace_id is not None:
            qs = qs.filter(workspace_id=workspace_id)
        else:
            qs = qs.filter(workspace_id__isnull=True)
        if kind == "archive":
            artifact_id = str(source.get("archive_artifact_id") or "").strip()
            if not artifact_id:
                return [], []
            qs = qs.filter(
                source__kind="archive",
                source__archive_artifact_id=artifact_id,
            )
        else:
            repository = str(source.get("repository") or "").strip()
            if not repository:
                return [], []
            matches = (
                Q(source__ref=wanted_ref)
                if wanted_ref
                else Q(source__ref="") | Q(source__ref__isnull=True)
            )
            if wanted_commit:
                matches |= Q(source__commit_sha__iexact=wanted_commit) | Q(
                    report__commit_sha__iexact=wanted_commit
                )
            qs = qs.filter(
                matches,
                source__kind="github",
                source__repository__iexact=repository,
            )
        scans = list(qs.order_by("-created_at")[:10])
    except DatabaseError:
        logger.warning(
            "harness_scan_required_names_lookup_failed organization=%s",
            org_id,
            exc_info=True,
        )
        return [], []
    if not scans:
        return [], []

    if kind == "github":

        def _commit_of(scan: AgentScan) -> str:
            report = scan.report or {}
            src = scan.source or {}
            return (
                str(report.get("commit_sha") or src.get("commit_sha") or "")
                .strip()
                .lower()
            )

        by_commit = [
            scan
            for scan in scans
            if wanted_commit and _commit_of(scan) == wanted_commit
        ]
        by_ref = [
            scan
            for scan in scans
            if scan not in by_commit
            and str((scan.source or {}).get("ref") or "").strip() == wanted_ref
        ]
        scans = [*by_commit, *by_ref]

    for scan in scans:
        agents = [
            item
            for item in (scan.report or {}).get("agents") or []
            if isinstance(item, Mapping)
        ]
        if not agents:
            continue
        in_folder = [
            item
            for item in agents
            if _normalize_scan_subfolder(item.get("subfolder")) == wanted_subfolder
        ]
        if wanted_entry:
            named = [
                item
                for item in agents
                if _normalize_scan_subfolder(item.get("entry")) == wanted_entry
            ] or [
                item
                for item in agents
                if any(
                    option["path"] == wanted_entry
                    for option in clean_entry_options(item.get("entry_options"))
                )
            ]
            matched = next(
                (item for item in named if item in in_folder),
                named[0] if named else None,
            )
        else:
            matched = in_folder[0] if len(in_folder) == 1 else None
        raw_names = matched.get("required_env_names") if matched else None
        raw_choices = matched.get("required_env_choices") if matched else None
        if isinstance(raw_names, list) or isinstance(raw_choices, list):
            req_names = filter_user_environment_names(
                raw_names if isinstance(raw_names, list) else []
            )
            req_choices = user_env_choices(
                raw_choices if isinstance(raw_choices, list) else [], req_names
            )
            return req_names, req_choices
    return [], []


def _scan_required_env_names(
    organization, payload: Mapping[str, Any], workspace_id=None
) -> list[str]:
    """The latest matching completed AgentScan's required env names."""
    return _scan_required_env_spec(organization, payload, workspace_id=workspace_id)[0]


def _picked_entry_text(payload: Mapping[str, Any]) -> str:
    """The entry file the payload names, as written, so a path that can't be used is
    reported rather than dropped."""
    for value in (
        (payload.get("metadata") or {}).get("agent_entry"),
        ((payload.get("agent") or {}).get("config") or {}).get("entry"),
        (payload.get("source") or {}).get("entry"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _entry_check(
    organization, payload: Mapping[str, Any], entry: str, workspace_id=None
) -> dict[str, Any] | None:
    """The picked entry file's check when the source inspection didn't run."""
    from simulate.services.harness_source_inspection import (
        entry_finding,
        finding_to_preflight_check,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    try:
        archive = _acquire_preflight_source_archive(organization, payload, workspace_id)
    except HostedHarnessError:
        return None
    subfolder = (payload.get("source") or {}).get("subfolder")
    finding = entry_finding(archive, entry, subfolder)
    return finding_to_preflight_check(finding) if finding is not None else None


def run_preflight_checks(
    organization,
    secret_payload,
    analysis=None,
    workspace_id=None,
    *,
    stored_secrets: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    scan_required_envs: list[str] | None = None,
    scan_required_choices: list[list[str]] | None = None,
    block_missing_credentials: bool = False,
):
    """The build preflight's checks of a payload; ``analysis`` (detected connectors,
    required files, scanned files) stands for scanning its source again, and
    ``scan_required_envs`` / ``scan_required_choices`` for looking up the agent scan again.

    Returns the checks, the credential readiness, the probe, any source error and the
    analysis used.
    """
    from simulate.services.hosted_harness import HostedHarnessError

    source_error = None
    source_inspection = None
    source_checks: list[dict[str, Any]] = []
    source_kind = secret_payload["source"]["kind"]
    if (
        analysis is None
        and _source_inspection_enabled()
        and source_kind not in {"remote", "provider", "website"}
    ):
        from simulate.services.harness_design_review import _PROVIDER_CONNECTORS
        from simulate.services.harness_source_inspection import (
            finding_to_preflight_check,
            inspect_source,
            manifest_finding,
        )

        try:
            archive = _acquire_preflight_source_archive(
                organization, secret_payload, workspace_id
            )
        except HostedHarnessError as exc:
            source_error = exc
            analysis = ([], [], 0, [], [], [])
        else:
            subfolder = secret_payload["source"].get("subfolder")
            source_inspection = inspect_source(
                archive,
                subfolder=subfolder,
                entry=_picked_entry_text(secret_payload),
            )
            agent = secret_payload["agent"]
            # A hosted provider build starts no repo entrypoint; it has none to pick.
            hosted_provider = str(agent.get("connector") or "") in _PROVIDER_CONNECTORS
            source_checks = [
                finding_to_preflight_check(finding)
                for finding in source_inspection.findings
                if not (
                    hosted_provider and finding.reason_code == "entrypoint_ambiguous"
                )
            ]
            if agent.get("mode") == "environment_backed":
                # The repo's lifecycle manifest must declare the platform built for.
                manifest = manifest_finding(
                    archive,
                    (agent.get("config") or {}).get("lifecycle_manifest"),
                    str(agent.get("connector") or ""),
                )
                if manifest is not None:
                    source_checks.append(finding_to_preflight_check(manifest))
            if source_inspection.has_blocker:
                empty_readiness = {
                    "missing": [],
                    "required_files": [],
                    "source_inspection": source_inspection,
                    "report": {
                        "scanned_files": source_inspection.files_read,
                        "detected_connectors": [],
                        "requirements": [],
                        "credential_choices": [],
                        "probe": [],
                    },
                }
                return (
                    source_checks,
                    empty_readiness,
                    [],
                    None,
                    ([], [], 0, [], [], []),
                )
            analysis = _analyze_source_archive(archive, secret_payload)
    if analysis is None:
        try:
            analysis = _preflight_source_connectors(
                organization, secret_payload, workspace_id
            )
        except HostedHarnessError as exc:
            source_error = exc
            analysis = _SourceAnalysis(([], [], 0, [], [], []))
    (
        detected,
        required_files,
        scanned,
        api_keys,
        optional_api_keys,
        nullable_api_keys,
    ) = scan_parts(analysis)
    prebuild_gate = getattr(analysis, "prebuild_gate", None)
    gate_required_envs = getattr(analysis, "gate_required_envs", ())
    gate_optional_envs = getattr(analysis, "gate_optional_envs", ())
    gate_either_or_groups = getattr(analysis, "gate_either_or_groups", ())
    if scan_required_envs is None or scan_required_choices is None:
        found_envs, found_choices = _scan_required_env_spec(
            organization, secret_payload, workspace_id=workspace_id
        )
        if scan_required_envs is None:
            scan_required_envs = found_envs
        if scan_required_choices is None:
            scan_required_choices = found_choices
    secret_readiness = _connector_credential_readiness(
        secret_payload,
        detected,
        scanned,
        required_files,
        api_keys,
        optional_api_keys,
        nullable_api_keys,
        stored_secrets=stored_secrets,
        scan_required_envs=scan_required_envs,
        scan_required_choices=scan_required_choices,
        gate_required_envs=gate_required_envs,
        gate_optional_envs=gate_optional_envs,
        gate_either_or_groups=gate_either_or_groups,
    )
    if source_inspection is not None:
        secret_readiness["source_inspection"] = source_inspection
        _attach_requirement_source_files(
            secret_readiness["report"]["requirements"],
            source_inspection.env_reads,
        )
    secret_probe = _preflight_credential_probe(secret_payload)
    secret_readiness["report"]["probe"] = secret_probe
    picked_entry = _picked_entry_text(secret_payload)
    secret_checks = _preflight_checks(
        secret_payload["source"]["kind"],
        source_error,
        scanned,
        secret_readiness["missing"],
        secret_readiness["required_files"],
        secret_probe,
        str(secret_payload["agent"].get("connector") or ""),
        credential_choices=secret_readiness["report"].get("credential_choices") or (),
        unverifiable_keys=secret_readiness.get("unverifiable") or (),
        prebuild_gate=prebuild_gate,
        block_missing_credentials=block_missing_credentials,
        picked_entry=picked_entry,
    )
    if (
        picked_entry
        and source_inspection is None
        and source_error is None
        and source_kind in {"archive", "github"}
    ):
        entry_check = _entry_check(
            organization, secret_payload, picked_entry, workspace_id
        )
        if entry_check is not None:
            source_checks.append(entry_check)
    if source_checks:
        secret_checks = [*source_checks, *secret_checks]
    rejected = _rejected_names(secret_probe)
    verdict, warnings, blocks, info_notes = _resolve_preflight_verdict(
        secret_checks,
        secret_probe,
        source_error,
        prebuild_gate,
        rejected,
        secret_readiness.get("missing_env_prompt"),
        picked_entry=picked_entry,
    )
    secret_readiness["verdict"] = verdict
    secret_readiness["warnings"] = warnings
    secret_readiness["blocks"] = blocks
    secret_readiness["info_notes"] = info_notes
    secret_readiness["prebuild_gate"] = prebuild_gate
    secret_readiness["report"]["verdict"] = verdict
    return (
        secret_checks,
        secret_readiness,
        secret_probe,
        source_error,
        (
            detected,
            required_files,
            scanned,
            api_keys,
            optional_api_keys,
            nullable_api_keys,
        ),
    )


def _sandbox_preflight_body(payload, report):
    """The declared preflight shape, rebuilt from what the sandbox server reports.

    Both providers answer the same endpoint, so they owe the same body. The
    sandbox already discovers credentials and inspects packaging; it just
    reports them in its own envelope, so its findings are mapped onto the
    declared shape rather than passed through. ``probe`` is empty because the
    sandbox holds no provider keys to try, and the snapshot names no image:
    those are Daytona facts, and inventing them here would make the readiness
    panel state something untrue.
    """
    from simulate.services.hosted_harness_gateway import (
        HOSTED_ENGINE_CATALOG,
        HOSTED_RUNTIME_CATALOG,
    )

    credentials = dict(report.get("credentials") or {})
    requirements = [
        item for item in credentials.get("requirements") or [] if isinstance(item, dict)
    ]
    missing = [
        str(item.get("environment_name") or item.get("id") or "")
        for item in requirements
        if item.get("required") and item.get("status") == "missing"
    ]
    required_files = [
        str(item.get("environment_name") or item.get("id") or "")
        for item in requirements
        if item.get("kind") == "file"
    ]
    checks = _preflight_checks(
        payload["source"]["kind"],
        None,
        int(credentials.get("scanned_files") or 0),
        missing,
        required_files,
        [],
        str((payload.get("agent") or {}).get("connector") or ""),
    )
    packaging = report.get("packaging") or {}
    checks.append(_packaging_check(packaging))
    # The sandbox decides readiness from packaging as well as credentials, so
    # its verdict leads and the checks explain it. Deriving the state from the
    # checks alone could report "connected" for a source the sandbox has
    # already refused to run.
    ready = bool(report.get("ready_to_submit"))
    credentials["probe"] = []
    return {
        "ready_to_submit": ready,
        "state": "connected" if ready else "failed",
        "checks": checks,
        "credentials": credentials,
        "rejected": [],
        "credential_files": sorted({str(name) for name in required_files}),
        "parallelism_enabled": False,
        "effective_parallelism": payload["runtime"]["parallelism"],
        "resource_profile": None,
        "snapshot": {
            "name": None,
            "digest": None,
            "engines": HOSTED_ENGINE_CATALOG,
            "runtimes": HOSTED_RUNTIME_CATALOG,
        },
    }


def _packaging_check(packaging):
    """Whether the sandbox can build the source, which only it inspects."""
    if not packaging:
        return _check(
            "packaging",
            "Source is buildable",
            "skipped",
            "the sandbox reported no packaging analysis",
        )
    if packaging.get("ready") and packaging.get("agent_runtime_packaged", True):
        selected = str(packaging.get("selected_path") or "").strip()
        return _check(
            "packaging",
            "Source is buildable",
            "passed",
            f"building from {selected}" if selected else "a build was found",
        )
    notes = [str(note) for note in packaging.get("notes") or [] if str(note).strip()]
    return _check(
        "packaging",
        "Source is buildable",
        "failed",
        notes[0] if notes else "no Dockerfile or compose file packages the agent",
        fix="Add a Dockerfile that runs the agent, or a compose file that starts it",
    )


_ORDINAL_WORDS = {
    word: number
    for number, word in enumerate(
        (
            "first second third fourth fifth sixth seventh eighth ninth tenth "
            "eleventh twelfth thirteenth fourteenth fifteenth sixteenth seventeenth "
            "eighteenth nineteenth twentieth"
        ).split(),
        start=1,
    )
}


def scenarios_meant(
    said: Any, suite: list[dict], numbering: dict[int, str] | None = None
) -> list[str]:
    """Scenario names from "4", "12-30", "12, 15, 18" or a name; `numbering` maps stored numbers."""
    by_number = numbering or {
        position: str(one.get("name") or "") for position, one in enumerate(suite, 1)
    }
    known = {str(one.get("name") or "") for one in suite}
    keys = {
        str(one.get("scenario_key") or ""): str(one.get("name") or "") for one in suite
    }
    from simulate.services.hosted_harness_gateway import _scenario_token

    # Older suites carry no scenario_key, so a row's hyphenated key must still find its name.
    loose = {
        _scenario_token(label): str(one.get("name") or "")
        for one in suite
        for label in (one.get("name"), one.get("scenario_key"))
        if label
    }
    found: list[str] = []

    def take(name: str) -> None:
        if name and name not in found:
            found.append(name)

    for piece in said if isinstance(said, (list, tuple)) else [said]:
        for part in re.split(r"[,\s]+(?:and\s+)?", str(piece or "").strip()):
            part = part.strip().strip(".")
            if not part:
                continue
            if part in known:
                take(part)
                continue
            if part in keys:
                take(keys[part])
                continue
            if _scenario_token(part) in loose:
                take(loose[_scenario_token(part)])
                continue
            span = re.fullmatch(r"(\d+)\s*(?:-|–|to|through)\s*(\d+)", part)
            if span:
                low, high = sorted((int(span.group(1)), int(span.group(2))))
                for number in range(low, high + 1):
                    take(by_number.get(number, ""))
                continue
            # "#4", "4th", "the fourth".
            plain = re.sub(
                r"^(?:the|scenario|no\.?|#)\s*", "", part, flags=re.IGNORECASE
            )
            plain = re.sub(r"(?<=\d)(?:st|nd|rd|th)$", "", plain, flags=re.IGNORECASE)
            if plain.isdigit():
                take(by_number.get(int(plain), ""))
                continue
            if plain.lower() in _ORDINAL_WORDS:
                take(by_number.get(_ORDINAL_WORDS[plain.lower()], ""))
    return found


def _scenario_row(reg: HostedHarnessScenario) -> dict[str, Any]:
    """The authored case; its optional scenario binding may be shared across cases."""
    return {
        "scenario_key": reg.scenario_key,
        "scenario_id": str(reg.scenario_id) if reg.scenario_id else None,
        "name": reg.name or reg.scenario_key,
        "instruction": reg.instruction,
        "use_case": reg.use_case,
        "call_execution_id": str(reg.call_execution_id)
        if reg.call_execution_id
        else None,
        "status": _scenario_status(reg),
        "surface_kind": reg.surface_kind,
        "surface_task": reg.surface_task,
    }


def _in_default_suite(environment: HostedHarnessJob, keys: list[str]) -> list[str]:
    """The keys a pinned run of this environment can select: its default suite's.

    A live row outside the default suite (one a backfill kept unmatched) would make the
    run refuse the whole selection.
    """
    from simulate.models import HarnessSuiteMember
    from simulate.services.harness_versioning.versions import pins_runs

    if not pins_runs(environment):
        return keys
    members = set(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", flat=True)
    )
    return [key for key in keys if key in members]


def _refuse_while_telephony_paused(
    payload: dict[str, Any], values: dict[str, str] | None = None
) -> None:
    """Refuse a run of a saved job, before anything is written, while the platform
    telephony its calls need is paused. ``auto`` resolves from the job's credential
    names and any ``values`` sent with the request, as the launch resolves it."""
    from simulate.services.hosted_harness_gateway import _effective_connector
    from simulate.services.phone_telephony import (
        refuse_while_platform_telephony_paused,
    )

    refs = (payload.get("agent") or {}).get("secret_refs") or {}
    credential_names = {**refs, **(values or {})}
    refuse_while_platform_telephony_paused(
        payload, _effective_connector(payload, credential_names)
    )


def _refuse_paused_run(
    environment: HostedHarnessJob,
    values: dict[str, str] | None = None,
    *,
    picks: Any = None,
    rerun_of: HostedHarnessJob | None = None,
    fix_run: Any = None,
    reproduce_import: Any = None,
) -> None:
    """Refuse a new Run of ``environment``, before anything is written, while the
    platform telephony its calls need is paused. Judged on the agent the Run would
    carry, as its payload is built: a resolved version with a credential set of its
    own runs its own agent, and a rerun of its source's version that source's."""
    if not getattr(settings, "HARNESS_PLATFORM_TELEPHONY_PAUSED", False):
        return
    from simulate.services.harness_agent_versions import (
        apply_agent_version,
        own_credential_set,
    )
    from simulate.services.hosted_harness import resolve_run_pins

    payload = copy.deepcopy(environment.payload or {})
    resolved = resolve_run_pins(
        environment,
        rerun_of=rerun_of,
        picks=picks,
        fix_run=fix_run,
        reproduce_import=reproduce_import,
    )
    runtime = resolved.runtime if resolved is not None else None
    if runtime is not None and own_credential_set(runtime):
        apply_agent_version(payload, runtime, environment_id=environment.id)
    elif (
        resolved is not None
        and resolved.rerun_of is not None
        and rerun_of is not None
        and resolved.agent_version_id == rerun_of.agent_version_id
    ):
        for name in ("source", "agent"):
            value = (rerun_of.payload or {}).get(name)
            if value:
                payload[name] = copy.deepcopy(value)
    _refuse_while_telephony_paused(payload, values)


def _rerun_credentials_agent(
    environment: HostedHarnessJob,
    source: HostedHarnessJob,
    secret_values: dict[str, str],
) -> Any:
    """The agent version a rerun with changed values runs: the source run's agent with
    these values over its set, checked here first. A source run without a side row
    takes the environment's default when that has a set of its own. ``None`` when the
    environment does not pin runs or neither has a side row, so they are stored as
    before.
    """
    from simulate.models import AgentVersion, HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import (
        change_credentials,
        changed_set_runnable,
        lent_side_row,
        own_credential_set,
        preflight_agent_version,
        preflight_failure_attribution,
        public_preflight_report,
    )
    from simulate.services.harness_versioning.versions import pins_runs
    from simulate.services.hosted_harness import HostedHarnessError

    def side_row(version_id):
        if not version_id:
            return None
        runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=version_id
            )
            .defer("credential_blob")
            .first()
        )
        return lent_side_row(environment, runtime)

    if not pins_runs(environment):
        return None
    parent_id = source.agent_version_id
    if side_row(parent_id) is None:
        default = side_row(environment.agent_version_id)
        if default is None or not own_credential_set(default):
            return None
        parent_id = environment.agent_version_id
    if parent_id is None:
        return None
    parent = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(
            id=parent_id,
            organization_id=environment.organization_id,
        )
        .first()
    )
    if parent is None:
        return None
    if not changed_set_runnable(environment, source, parent, list(secret_values)):
        raise HostedHarnessError(
            "version_not_runnable",
            "These versions haven't been run together yet and building them is"
            " turned off",
            status_code=422,
        )
    # Checked here and never made a default: the rerun runs it as a pick.
    version = change_credentials(
        environment, secret_values=secret_values, parent=parent, activate=False
    )
    result = preflight_agent_version(version, activate=False)
    if result.status != HarnessAgentVersionRuntime.PreflightStatus.PASSED:
        raise HostedHarnessError(
            "agent_preflight_failed",
            "The changed credentials didn't pass their check, so nothing was rerun",
            status_code=422,
            details={
                "attribution": preflight_failure_attribution(result.report),
                "agent_version_id": str(version.id),
                "preflight_report": public_preflight_report(result.report),
            },
        )
    return version


def _builds_connected_agent(organization, workspace, payload) -> bool:
    """Whether a creation binds to an agent connected on the Agents page, whose
    version already passed its own check and lends the environment its credentials.
    The agent must be the workspace's own and able to run the connector asked for,
    the same test the bind itself applies."""
    from simulate.models import AgentDefinition
    from simulate.services.harness_agent_versions import (
        _connector_agent_type,
        connected_agent,
    )
    from simulate.services.voice_binding import workspace_scope_q

    raw = ((payload.get("metadata") or {}).get("agent_definition_id")) or ""
    try:
        definition_id = uuid.UUID(str(raw))
    except ValueError:
        return False
    definition = (
        AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(workspace, organization.id),
            id=definition_id,
            organization=organization,
            deleted=False,
        )
        .only("id", "agent_type")
        .first()
    )
    if definition is None or not connected_agent(definition_id):
        return False
    connector = str((payload.get("agent") or {}).get("connector") or "auto").lower()
    return connector == "auto" or definition.agent_type == _connector_agent_type(
        connector
    )


def _environment_agent_maker(
    organization,
    payload,
    secret_values,
    analysis,
    user,
    repository_id=None,
    workspace=None,
    version_bound=False,
    agent_reused=False,
    source_fingerprint=None,
    admitted=None,
    form_required_names=(),
    form_required_choices=(),
):
    """Check a creation's credentials now; the returned hook makes its agent and first
    version inside the job's transaction. An adaptation binds a version that exists, and its
    composition reads the same stored secrets: it is checked, but gets no agent of its own.
    A creation ``agent_reused`` builds an agent connected already, on its keys: unchecked.
    ``admitted`` is what admission matched, which the hook binds; it is held here, in
    memory, never written to the job."""
    from simulate.services.harness_agent_versions import (
        CreationCheck,
        check_creation_credentials,
        ensure_environment_agent,
        submitted_credentials,
    )
    from simulate.services.harness_credentials import is_names_only_ref

    secret_refs = payload["agent"]["secret_refs"]
    if version_bound or agent_reused:
        secret_refs = {
            alias: ref
            for alias, ref in secret_refs.items()
            if not is_names_only_ref(ref)
        }
    secret_submitted = submitted_credentials(
        organization, secret_refs, secret_values, workspace
    )
    if (
        _credential_reuse_guard_enabled()
        and agent_reused
        and admitted is not None
        and admitted.version_id is not None
    ):
        from simulate.services.harness_agent_versions import (
            fork_reused_version_with_credentials,
            reused_credentials_differ,
        )

        submitted_values = {
            **secret_submitted.secret_set.env,
            **secret_submitted.provider_secrets,
        }
        submitted_files = tuple(secret_submitted.secret_set.files.values())
        if (submitted_values or submitted_files) and reused_credentials_differ(
            organization,
            workspace,
            payload,
            admitted.version_id,
            submitted_values,
            submitted_files=submitted_files,
        ):
            child = fork_reused_version_with_credentials(
                organization,
                parent_version_id=admitted.version_id,
                secret_values=submitted_values,
                secret_files=submitted_files,
                user=user,
            )
            admitted = replace(admitted, version_id=child.id)
    bound = version_bound or _builds_connected_agent(organization, workspace, payload)
    check = (
        # Not run for a connected agent or a pinned version: no answer to which
        # names it needs.
        CreationCheck(report={}, required_variable_names=None)
        if bound or agent_reused
        else check_creation_credentials(
            organization, payload, secret_submitted, analysis, workspace=workspace
        )
    )

    if (
        form_required_names or form_required_choices
    ) and check.required_variable_names is not None:
        required = sorted({*check.required_variable_names, *form_required_names})
        check = CreationCheck(
            report=check.report,
            required_variable_names=required,
            required_variable_choices=user_env_choices(
                [*(check.required_variable_choices or []), *form_required_choices],
                required,
            )
            or None,
        )

    if (payload.get("metadata") or {}).get("adaptation"):
        return _secret_ref_minter(secret_values)

    def make(job) -> None:
        ensure_environment_agent(
            job,
            submitted=secret_submitted,
            check=check,
            user=user,
            repository_id=repository_id,
            source_fingerprint=source_fingerprint,
            agent_reused=agent_reused,
            admitted=admitted,
        )

    return make


def _with_design_review(on_create, runtime, contract, moved=False):
    from simulate.services.harness_design_review import (
        begin_design_review,
        move_build_to,
    )

    def make(job) -> None:
        if on_create is not None:
            on_create(job)
        if moved:
            move_build_to(job, runtime)
        begin_design_review(job, runtime, contract)

    return make


def _with_recorded_build(on_create, runtime):
    """The creation of a build made from ``runtime``, a row recorded at build time:
    the job is marked as built from it under the agent's lock before anything else
    runs, and sealed with the digest of its agent settings once all of it has."""
    from simulate.services.harness_agent_versions import (
        seal_recorded_build,
        stamp_recorded_build,
    )

    def make(job) -> None:
        stamp_recorded_build(job, runtime)
        if on_create is not None:
            on_create(job)
        seal_recorded_build(job)

    return make


# TODO: delete with the HARNESS_VERSIONING_ENABLED kill switch.
def _secret_ref_minter(secret_values):
    """A hook storing the values after the request digest, so a replay mints none."""
    from simulate.services.harness_credentials import mint_secret_refs

    def mint(job) -> None:
        agent = job.payload["agent"]
        minted = mint_secret_refs(job.organization, secret_values)
        job.payload = {
            **job.payload,
            "agent": {**agent, "secret_refs": {**agent["secret_refs"], **minted}},
        }
        job.save(update_fields=["payload", "updated_at"])

    return mint


def _mint_sandbox_values(request, minted: list | None = None) -> Response | None:
    """Store submitted values as the sandbox server's refs, in place of the names-only
    ones seeded for them; refused without an organization. ``minted`` collects the
    stored rows' (organization, key) so a caller that only checks can remove them."""
    from simulate.services.harness_credentials import (
        infer_credential_purpose,
        mint_secret_refs,
    )

    data = request.validated_data
    secret_values = {
        alias: secret_value
        for alias, secret_value in (data.pop("credential_values", None) or {}).items()
        if secret_value
    }
    if not secret_values:
        return None
    organization = request_organization(request)
    if organization is None:
        return Response(
            {"detail": "an organization is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    existing_refs = data["agent"].get("secret_refs") or {}
    grouped: dict[str, dict[str, str]] = {}
    for alias, secret_value in secret_values.items():
        existing_ref = existing_refs.get(alias)
        purpose = (
            existing_ref.get("purpose")
            if isinstance(existing_ref, dict) and existing_ref.get("purpose")
            else infer_credential_purpose(alias, data)
        )
        grouped.setdefault(str(purpose), {})[alias] = secret_value
    keys: list = []
    refs: dict[str, dict[str, str]] = {}
    try:
        for purpose, values in grouped.items():
            refs.update(mint_secret_refs(organization, values, keys, purpose=purpose))
    finally:
        # Recorded as each row is stored, so a value that fails part way still
        # leaves the earlier rows removable.
        if minted is not None:
            minted.extend((organization, key) for key in keys)
    data["agent"]["secret_refs"] = {**existing_refs, **refs}
    return None


def _refuse_browser_on_sandbox(data: dict[str, Any]) -> Response | None:
    """Refuse a browser section, or sites sent in metadata, on the sandbox server provider.

    It has no browser environment, and it sends a request's metadata on as it came, so neither
    would be read as the hosted provider reads them.
    """
    from simulate.services.hosted_harness import HostedHarnessError

    if data.get("browser") is None and "browser_allowed_sites" not in (
        data.get("metadata") or {}
    ):
        return None
    refusal = HostedHarnessError(
        "browser_environment_unsupported",
        "Browser environments run only on the hosted harness provider.",
        status_code=400,
    )
    return Response(refusal.as_dict(), status=refusal.status_code)


def _remove_minted_values(minted) -> None:
    """Delete the vault rows a check stored, so a check leaves none behind."""
    from simulate.models import HostedHarnessSecret

    for organization, key in minted:
        HostedHarnessSecret.all_objects.filter(
            organization=organization, name=key
        ).delete()


def _source_run(environment: HostedHarnessJob, source_run_id: Any) -> HostedHarnessJob:
    """A finished run of ``environment`` a user may see, by test execution or run id."""
    from simulate.selectors.runs import user_environment_runs
    from simulate.services.hosted_harness import HostedHarnessError

    run = (
        user_environment_runs(environment)
        .filter(Q(test_execution_id=source_run_id) | Q(run_id=source_run_id))
        .filter(deleted=False)
        .select_related("test_execution")
        .first()
    )
    if run is None:
        raise HostedHarnessError(
            "source_run_not_found", "source run was not found", status_code=404
        )
    if run.state not in {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }:
        raise HostedHarnessError(
            "source_run_not_terminal",
            f"the source run cannot be re-run while it is {run.state}",
            status_code=409,
        )
    return run


def _rerun_keys(
    run: HostedHarnessJob, only: str, *, hidden: tuple[str, ...] = ()
) -> list[str]:
    """The run's scenarios whose result over all their trials is ``only``."""
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.run_reliability_v3 import (
        run_ended,
        scenario_result,
        scenario_rollup_outcomes,
    )

    execution = run.test_execution
    by_scenario = (
        scenario_rollup_outcomes([execution])[execution.id] if execution else {}
    )
    ended = run_ended(execution)
    keys = sorted(
        key
        for key, outcomes in by_scenario.items()
        if scenario_result(outcomes, ended=ended) == only and key not in hidden
    )
    if not keys:
        raise HostedHarnessError(
            "rerun_selection_empty",
            f"the source run has no {only} scenarios",
            status_code=400,
        )
    return keys


def _should_dispatch_run_replay(
    created: bool,
    requeued: Any,
    child: Any,
    *,
    is_workflow_running: Callable[[str], bool] | None = None,
) -> bool:
    """Return True when a run POST should start or join the gateway workflow.

    A same-key replay of a ``QUEUED`` run re-dispatches only when Temporal
    confirms the workflow is not running (e.g. a web worker exited after
    committing the row and before starting Temporal). If the workflow is still
    alive or Temporal cannot be queried, return False so we never blindly
    re-dispatch an active run.
    """
    if created or requeued is not None:
        return True
    if getattr(child, "state", None) != HostedHarnessJob.State.QUEUED:
        return False
    check_running = is_workflow_running
    if check_running is None:
        from simulate.temporal.client import hosted_harness_gateway_workflow_running

        check_running = hosted_harness_gateway_workflow_running
    try:
        return not bool(check_running(str(child.id)))
    except Exception:  # noqa: BLE001 - fail safe: avoid blind re-dispatch when Temporal is unreachable
        logger.warning(
            "hosted harness replay workflow liveness check failed job=%s",
            getattr(child, "id", None),
            exc_info=True,
        )
        return False


def admit_hosted_job(
    organization,
    workspace,
    user,
    payload: dict,
    idempotency_key: str,
    base_url: str,
    *,
    secret_values: Mapping[str, str] | None = None,
    request_digest: str | None = None,
    select_sources: Callable[[HostedHarnessJob], None] | None = None,
    form_required_names: Sequence[str] = (),
    form_required_choices: Sequence[Sequence[str]] = (),
    hold_until_checked: bool = False,
) -> tuple[HostedHarnessJob, bool]:
    """Validate and admit one hosted job payload; the caller starts its workflow.

    Raises ``HostedHarnessError`` for a refusal (``SchedulerUnavailable`` for
    unexpected storage/scheduler failures) and lets usage-limit refusals
    propagate. ``select_sources(job)`` runs inside the creating transaction when
    the job names a source selection. ``request_digest`` is of the client's
    request, when the payload resolves more than it.
    """
    from simulate.serializers.harness_job import names_agent_version
    from simulate.services.harness_agent_versions import (
        advisory_xact_lock,
        uploaded_fingerprint,
    )
    from simulate.services.harness_design_review import (
        design_review_pending,
        review_contract_for,
        review_wanted,
        unreviewed_build,
    )
    from simulate.services.harness_versioning.versions import versioning_enabled
    from simulate.services.hosted_harness import (
        HostedHarnessError,
        SchedulerUnavailable,
        create_hosted_job,
        find_replayed_job,
        idempotency_lock_name,
    )

    # Stripped here so HTTP and service callers produce identical digests and
    # job payloads, and plaintext credentials never reach checks or the DB row.
    popped_secrets = payload.pop("credential_values", None) or {}
    merged_secrets = dict(popped_secrets)
    if secret_values:
        merged_secrets.update(secret_values)
    secret_values = merged_secrets

    popped_req_names = payload.pop("required_env_names", None) or ()
    if not form_required_names and popped_req_names:
        form_required_names = popped_req_names

    popped_req_choices = payload.pop("required_env_choices", None) or ()
    if not form_required_choices and popped_req_choices:
        form_required_choices = popped_req_choices

    if payload.pop("hold_until_checked", False) is True:
        hold_until_checked = True

    if test_focus := payload.pop("test_focus", None):
        payload.setdefault("metadata", {})["test_focus"] = test_focus

    client_digest = request_digest or canonical_digest(payload)
    # This uses only references/configuration and deployment env presence.
    # Definitive launch validation runs again after vault resolution.
    version_bound = False
    agent_reused = False
    # What admission matched, held in memory for the creation hook's bind.
    admitted = None
    # Why the agent this creation would reuse can't lend it its key, if it can't:
    # its bind would refuse it, so it is refused below before anything is written.
    reused_refusal = None
    # The row recorded at build time this creation is built from, if it is: only
    # the record branch below sets it, and only its job reads that row's values.
    recorded_build = None
    # Looked up before any version is read, whatever the request names: a
    # same-key replay answers with its job even when the version it was
    # built on was discarded since, or has nothing stored.
    replay = find_replayed_job(
        organization,
        payload,
        idempotency_key=idempotency_key,
        workspace=workspace,
        request_digest=client_digest,
    )
    try:
        # A same-key replay builds what its job was admitted with, never the
        # production version of now.
        replayed_version_id = _replayed_version_id(
            organization,
            payload,
            idempotency_key=idempotency_key,
            workspace=workspace,
            request_digest=client_digest,
        )
        connected_runtime = _connected_build_runtime(
            organization.id,
            workspace,
            payload,
            replayed_version_id=replayed_version_id,
        )
        from simulate.services.harness_agent_versions import (
            ADMITTED_VERSION_KEY,
            named_match,
        )

        if connected_runtime is not None:
            admitted = named_match(connected_runtime)
        elif replayed_version_id is not None and not (
            payload.get("metadata") or {}
        ).get("agent_definition_id"):
            from simulate.services.harness_agent_versions import _side_row

            # A replay of a reused agent's build: its job's version, never
            # production resolved again, and no readiness asked again.
            connected_runtime = _side_row(replayed_version_id)
            agent_reused = connected_runtime is not None
        else:
            from simulate.services.harness_agent_versions import (
                _require_ready,
                reused_agent_version,
            )

            # Matched on the request as submitted, before its source is
            # rewritten below. A version the creation names is read through the
            # agent it reuses, so the version reviewed is the one built.
            reused = _admitted_reuse(organization.id, workspace, payload)
            if reused is not None:
                admitted, connected_runtime = reused
            _, reused_refusal = reused_agent_version(
                organization.id, getattr(workspace, "id", None), payload
            )
            agent_reused = connected_runtime is not None
            if agent_reused:
                # Never build on a version still being read or checked; the
                # binder refuses it again.
                _require_ready(connected_runtime)
                if legacy_refusal := _legacy_reused_version_refusal(connected_runtime):
                    raise legacy_refusal
        if connected_runtime is not None:
            payload["source"] = _connected_build_source(connected_runtime, payload)
            metadata = payload.get("metadata") or {}
            if not metadata.get("agent_version_id"):
                # Pinned now: the review reads this version, and the binder
                # builds it even if production moves before the job is made.
                payload["metadata"] = {
                    **metadata,
                    ADMITTED_VERSION_KEY: str(connected_runtime.agent_version_id),
                }
        else:
            connected_runtime = _environment_build_runtime(
                organization.id, workspace, payload
            )
            if connected_runtime is not None:
                from simulate.services.harness_agent_versions import (
                    apply_agent_version,
                )

                apply_agent_version(payload, connected_runtime)
                version_bound = True
    except HostedHarnessError:
        if replay is None:
            raise
        # A replay answers with its job, whatever its version reads as now.
        connected_runtime = _replayed_job_runtime(replay, payload)
        version_bound = False
        agent_reused = False
        admitted = None
        reused_refusal = None
    except (ValueError, ValidationError) as exc:
        if replay is None and (payload.get("metadata") or {}).get("agent_version_id"):
            # A build of a named version reads and builds that version or
            # nothing: another version must never stand in for it.
            raise _named_version_unreadable(payload["metadata"]) from exc
        connected_runtime = (
            None if replay is None else _replayed_job_runtime(replay, payload)
        )
        version_bound = False
        agent_reused = False
        admitted = None
        reused_refusal = None
    if (
        replay is None
        and connected_runtime is None
        and (payload.get("source") or {}).get("kind") == "provider"
        and names_agent_version(payload["agent"], payload.get("metadata"))
    ):
        # A version made before versions were recorded is checked now and
        # recorded, then built as a connected agent's; else it is refused below.
        from simulate.services.harness_agent_versions import (
            named_match,
            record_version_at_build,
        )

        recorded = record_version_at_build(
            organization.id,
            getattr(workspace, "id", None),
            payload.get("metadata") or {},
            user,
        )
        if recorded is not None:
            payload["source"] = _connected_build_source(recorded, payload)
            if configured_runtime(recorded):
                from simulate.services.harness_agent_versions import (
                    apply_agent_version,
                )

                apply_agent_version(payload, recorded)
            connected_runtime = recorded
            recorded_build = recorded
            version_bound = True
            admitted = named_match(recorded)
    connected_build = connected_runtime is not None
    source = payload.get("source") or {}
    named_entry = source_entry((payload.get("metadata") or {}).get("agent_entry"))
    if (
        source.get("kind") in {"github", "archive"}
        and named_entry
        and not source.get("entry")
    ):
        source = {**source, "entry": named_entry}
        payload["source"] = source
    if (
        not connected_build
        and source.get("kind") == "github"
        and source.get("commit_sha")
        and source.get("commit_sha_explicit") is True
    ):
        # A scanned branch head is not an explicit pin. Only the caller's
        # separate intent signal opts this environment out of watching.
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "agent_source_explicit_commit": True,
        }
    review_contract = (
        review_contract_for(connected_runtime)
        if connected_build and not unreviewed_build(payload)
        else None
    )
    review_pending = review_contract is not None or (
        review_wanted(payload, connected_runtime)
        and (connected_build or versioning_enabled())
    )
    from simulate.services.harness_agent_versions import MATCH_NAMED
    from simulate.services.harness_held_builds import (
        HOLD_KEY,
        HOLD_STAGE,
        hold_record,
        waits_for_check,
    )

    held = (
        hold_until_checked
        and replay is None
        and admitted is not None
        and admitted.kind == MATCH_NAMED
        and select_sources is None
        and not configured_runtime(connected_runtime)
        and waits_for_check(connected_runtime, payload.get("metadata") or {})
    )
    if (
        replay is None
        and not connected_build
        and (payload.get("source") or {}).get("kind") == "provider"
        and names_agent_version(payload["agent"], payload.get("metadata"))
    ):
        from simulate.services.harness_agent_versions import (
            VERSION_UNOWNED,
            named_version_refusal,
        )

        reason = named_version_refusal(
            organization.id,
            workspace,
            payload.get("metadata") or {},
        )
        if reason == VERSION_UNOWNED:
            refusal = HostedHarnessError(
                "version_not_buildable",
                "This agent version can't be built from here: its agent is not"
                " connected on the Agents page. Connect the agent to make a version"
                " that can be built",
                status_code=409,
                details={"reason": reason},
            )
        else:
            refusal = _unchecked_version_refusal(
                organization.id, workspace, payload.get("metadata") or {}
            )
        raise refusal
    # As the build preflight refuses it: a version, or an agent named with no
    # version, that has nothing stored to build from.
    unstored = (
        None
        if connected_build or replay is not None
        else (
            _unstored_version_refusal(organization.id, workspace, payload)
            or _unowned_named_version_refusal(organization.id, workspace, payload)
            or _unstored_agent_refusal(organization.id, workspace, payload)
        )
    )
    if unstored is not None:
        raise unstored
    available_names: list[str] = []
    if connected_build:
        from simulate.services.harness_agent_versions import (
            version_credential_names,
        )

        available_names = [
            *version_credential_names(connected_runtime),
            *secret_values,
        ]
    from simulate.services.hosted_harness_gateway import _effective_connector
    from simulate.services.hosted_harness_ingress import (
        refuse_callbacks_without_ingress,
    )
    from simulate.services.phone_telephony import (
        refuse_while_platform_telephony_paused,
    )

    # Before anything is written, a replay included: `auto` resolves from the
    # credential names as the launch resolves it, never from their values.
    credential_names = dict.fromkeys(
        [*payload["agent"]["secret_refs"], *secret_values, *available_names]
    )
    refuse_while_platform_telephony_paused(
        payload, _effective_connector(payload, credential_names)
    )
    _validate_secret_refs_hosted(payload["agent"]["secret_refs"])
    _validate_phone_connectivity(payload)
    _validate_known_hosted_egress(payload, base_url)
    refuse_callbacks_without_ingress(payload)
    _refuse_unpaired_browser_build(connected_runtime, payload)
    # A replay answers with its job, whatever GitHub says now.
    replayed = find_replayed_job(
        organization,
        payload,
        idempotency_key=idempotency_key,
        workspace=workspace,
        request_digest=client_digest,
    )
    if replayed is None:
        from simulate.services.hosted_harness_gateway import (
            require_website_remote_browser,
        )

        require_website_remote_browser(payload)
    if replayed is None and reused_refusal is not None:
        # Before anything is written or spent, as its bind would refuse it; a
        # replay answers with its job.
        raise reused_refusal
    if replayed is None and source.get("kind") == "bundle":
        from simulate.services.harness_bundle_upload import prepare_bundle_job

        bundle = prepare_bundle_job(
            organization_id=organization.id,
            workspace_id=getattr(workspace, "id", None),
            bundle_artifact_id=source["bundle_artifact_id"],
        )
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            **bundle.job_metadata(),
        }
    reuse_override_pending: tuple[dict[str, str], tuple[Any, ...]] | None = None
    if replayed is None and connected_build:
        from simulate.services.harness_agent_versions import (
            _require_ready,
            browser_gate,
            refuse_rejected_values,
            reused_credentials_differ,
            submitted_credentials,
            values_gate,
        )
        from simulate.services.harness_credentials import is_names_only_ref

        if configured_runtime(connected_runtime):
            # A LiveKit or phone version whose check has not passed is
            # never built, with versioning on or off.
            _require_ready(connected_runtime)
        # Before anything is spent; a replay answers with its job.
        browser_gate(connected_runtime, payload=payload)
        values_gate(connected_runtime)
        if (
            _credential_reuse_guard_enabled()
            and agent_reused
            and admitted is not None
            and admitted.version_id is not None
        ):
            non_names_refs = {
                alias: ref
                for alias, ref in (payload["agent"].get("secret_refs") or {}).items()
                if not is_names_only_ref(ref)
            }
            if secret_values or non_names_refs:
                submitted_for_guard = submitted_credentials(
                    organization, non_names_refs, secret_values, workspace
                )
                submitted_vals = {
                    **submitted_for_guard.secret_set.env,
                    **submitted_for_guard.provider_secrets,
                }
                submitted_files = tuple(submitted_for_guard.secret_set.files.values())
                if (submitted_vals or submitted_files) and reused_credentials_differ(
                    organization,
                    workspace,
                    payload,
                    admitted.version_id,
                    submitted_vals,
                    submitted_files=submitted_files,
                ):
                    reuse_override_pending = (submitted_vals, submitted_files)
        if reuse_override_pending is None:
            refuse_rejected_values(connected_runtime)
    if replayed is None and versioning_enabled() and not connected_build:
        from simulate.services.harness_agent_changes import (
            validate_github_source,
        )

        # Before the source is cloned; GitHub is asked once replays are out.
        validate_github_source(payload, lookup=False)
    if replayed is None:
        _validate_github_installation(
            organization.id, getattr(workspace, "id", None), payload
        )
    from simulate.services.harness_usage import (
        require_harness_run_usage,
        require_harness_source_call_usage,
    )

    if select_sources is None or review_pending:
        require_harness_run_usage(str(organization.id), payload)
    source_analysis = _validate_required_credential_files(
        organization,
        payload,
        getattr(workspace, "id", None),
        available_names=available_names,
        values=secret_values,
        stored_secrets=_stored_secrets_for(
            connected_runtime if connected_build else None
        ),
        refuse_blocked=replayed is None,
    )
    if select_sources is None or review_pending:
        require_harness_source_call_usage(
            str(organization.id),
            payload,
            source_analysis[0] if source_analysis else (),
        )
    if reuse_override_pending is not None and admitted is not None:
        from simulate.services.harness_agent_versions import (
            ADMITTED_VERSION_KEY,
            _side_row,
            fork_reused_version_with_credentials,
        )

        submitted_vals, submitted_files = reuse_override_pending
        # Fork and preflight after usage/file gates and outside the job's
        # atomic block so over-quota calls never fork, and a failed
        # non-activated child version stays recorded while parent stays untouched.
        child = fork_reused_version_with_credentials(
            organization,
            parent_version_id=admitted.version_id,
            secret_values=submitted_vals,
            secret_files=submitted_files,
            user=user,
        )
        admitted = replace(admitted, version_id=child.id)
        connected_runtime = _side_row(child.id)
        metadata = payload.get("metadata") or {}
        if not metadata.get("agent_version_id"):
            payload["metadata"] = {
                **metadata,
                ADMITTED_VERSION_KEY: str(child.id),
            }
    from simulate.services.hosted_harness_gateway import resolve_detected_connector

    # Settled once, here, before the job and its agent version are stored: an
    # ``auto`` job whose source uses Vapi or Retell and that carries that
    # provider's complete credential family is stored on that connector. Every
    # launch reads the stored connector and never infers one from key names.
    # A build of an existing agent version takes that version's connector,
    # settled when the version itself was checked.
    if not connected_build:
        payload = resolve_detected_connector(
            payload, source_analysis[0] if source_analysis else ()
        )
    design_runtime = connected_runtime
    if review_pending and replayed is None and not held:
        from simulate.services.harness_design_review import refreshed_agent

        design_runtime = refreshed_agent(connected_runtime)
    design_moved = design_runtime is not connected_runtime
    try:
        # Asked of storage, so before the transaction and its lock. Only a creation
        # that makes an agent version of its own has a use for it.
        source_fingerprint = None
        if (
            replayed is None
            and versioning_enabled()
            and not version_bound
            and not (payload.get("metadata") or {}).get("adaptation")
            and not _builds_connected_agent(organization, workspace, payload)
        ):
            source_fingerprint = uploaded_fingerprint(
                organization.id, payload.get("source") or {}
            )
        if held:
            payload["metadata"] = {
                **payload["metadata"],
                HOLD_KEY: hold_record(connected_runtime),
            }
        prepared_job_id = None
        bundle_authoring_key = None
        if replayed is None and source.get("kind") == "bundle":
            from simulate.services.harness_bundle_upload import (
                store_bundle_authoring,
            )

            prepared_job_id = uuid.uuid4()
            bundle_authoring_key = store_bundle_authoring(
                organization.id,
                getattr(workspace, "id", None),
                source["bundle_artifact_id"],
                prepared_job_id,
            )
        with transaction.atomic():
            # A same-key create waits here and then replays the first's job, so
            # credentials are checked once; a replay never reads them again.
            advisory_xact_lock(idempotency_lock_name(organization, idempotency_key))
            replayed = find_replayed_job(
                organization,
                payload,
                idempotency_key=idempotency_key,
                workspace=workspace,
                request_digest=client_digest,
            )
            on_create = None
            if replayed is None and versioning_enabled():
                from simulate.services.harness_agent_changes import (
                    validate_github_source,
                )

                # A replay answers with its job, whatever GitHub says now.
                repository_id = (
                    None
                    if connected_build
                    else validate_github_source(
                        payload,
                        organization_id=organization.id,
                        workspace_id=getattr(workspace, "id", None),
                    )
                )
                on_create = _environment_agent_maker(
                    organization,
                    payload,
                    secret_values,
                    source_analysis,
                    user,
                    repository_id,
                    workspace=workspace,
                    version_bound=version_bound,
                    agent_reused=agent_reused,
                    source_fingerprint=source_fingerprint,
                    admitted=admitted,
                    form_required_names=form_required_names,
                    form_required_choices=form_required_choices,
                )
            elif replayed is None and secret_values:
                on_create = _secret_ref_minter(secret_values)
            if review_pending and not held:
                on_create = _with_design_review(
                    on_create,
                    design_runtime,
                    None if design_moved else review_contract,
                    design_moved,
                )
            if recorded_build is not None:
                # Outermost: marked before the bind reads it, sealed after every
                # step of the creation has written the job's agent settings.
                on_create = _with_recorded_build(on_create, recorded_build)
            job, created = create_hosted_job(
                organization,
                payload,
                idempotency_key=idempotency_key,
                workspace=workspace,
                on_create=on_create,
                request_digest=client_digest,
                job_id=prepared_job_id,
                state=(
                    HostedHarnessJob.State.RECEIVED
                    if review_pending or held
                    else HostedHarnessJob.State.QUEUED
                ),
            )
            if created and held:
                job.current_stage = HOLD_STAGE
                job.save(update_fields=["current_stage", "updated_at"])
            if created and source.get("kind") == "bundle":
                job.payload["metadata"]["authoring_object_key"] = bundle_authoring_key
                job.bundle_digest = payload["metadata"]["bundle_digest"]
                job.save(update_fields=["payload", "bundle_digest", "updated_at"])
            if select_sources is not None and created:
                from simulate.services.harness_designs import AWAITING_REVIEW

                if not design_review_pending(job):
                    job.current_stage = AWAITING_REVIEW
                    job.save(update_fields=["current_stage", "updated_at"])
                select_sources(job)
                job.refresh_from_db()
    except HostedHarnessError:
        raise
    except Exception as exc:
        logger.warning(
            "harness_create_failed org=%s error=%s",
            organization.id,
            type(exc).__name__,
        )
        raise SchedulerUnavailable() from exc
    return job, created


def preflight_payload(
    organization,
    workspace,
    payload: dict[str, Any],
    base_url: str,
) -> tuple[dict[str, Any], int]:
    """Request-free hosted-job preflight shared by HTTP views and certification."""
    preflight_started = time.monotonic()
    from simulate.services.harness_agent_versions import (
        _require_ready,
        reused_agent_version,
        version_definition_id,
    )
    from simulate.services.harness_capacity import (
        InsufficientSandboxResourcesError,
        configured_capacity,
    )
    from simulate.services.hosted_harness import HostedHarnessError, clamp_parallelism
    from simulate.services.hosted_harness_gateway import (
        HOSTED_ENGINE_CATALOG,
        HOSTED_RUNTIME_CATALOG,
    )
    from simulate.services.hosted_harness_ingress import (
        refuse_callbacks_without_ingress,
    )
    from simulate.services.hosted_sandbox import (
        sandbox_provider_name,
        sandbox_runtime_reference,
    )

    org_id = getattr(organization, "id", None)
    try:
        from simulate.services.hosted_harness_gateway import (
            require_website_remote_browser,
        )

        _validate_secret_refs_hosted(payload["agent"]["secret_refs"])
        _validate_phone_connectivity(payload)
        require_website_remote_browser(payload)
        _validate_github_installation(
            org_id,
            getattr(workspace, "id", None),
            payload,
        )
        _validate_known_hosted_egress(payload, base_url)
        refuse_callbacks_without_ingress(payload)
        if organization is not None:
            _refuse_unpaired_browser_build(
                _build_runtime(organization.id, workspace, payload),
                payload,
            )
    except HostedHarnessError as exc:
        return exc.as_dict(), exc.status_code

    try:
        connected_runtime = _reused_build_runtime(org_id, workspace, payload)
    except HostedHarnessError as exc:
        return exc.as_dict(), exc.status_code
    _, reused_refusal = reused_agent_version(
        org_id, getattr(workspace, "id", None), payload
    )
    named = None
    if (payload.get("metadata") or {}).get("agent_definition_id"):
        try:
            named = _connected_build_runtime(org_id, workspace, payload)
        except HostedHarnessError as exc:
            return exc.as_dict(), exc.status_code
        if named is None:
            named = _environment_build_runtime(org_id, workspace, payload)
        if named is not None and configured_runtime(named):
            connected_runtime = named
    unstored = (
        (
            _unstored_version_refusal(org_id, workspace, payload)
            or _unowned_named_version_refusal(org_id, workspace, payload)
            or _unstored_agent_refusal(org_id, workspace, payload)
        )
        if connected_runtime is None and named is None
        else None
    )
    not_ready = None
    built_runtime = named if named is not None else connected_runtime
    legacy_refusal = _legacy_reused_version_refusal(built_runtime)
    if built_runtime is not None and configured_runtime(built_runtime):
        try:
            _require_ready(built_runtime)
        except HostedHarnessError as exc:
            not_ready = exc.message
    try:
        payload = _with_reused_agent_names(connected_runtime, payload)
    except HostedHarnessError as exc:
        return exc.as_dict(), exc.status_code
    runtime = payload["runtime"]
    checks, credentials, probe, source_error, _analysis = run_preflight_checks(
        organization,
        payload,
        workspace_id=getattr(workspace, "id", None),
        stored_secrets=_stored_secrets_for(built_runtime),
    )
    if reused_refusal is not None:
        # The creation would be refused for the agent it reuses: not ready.
        checks.append(
            _check(
                "credentials",
                "Provider key",
                "failed",
                reused_refusal.message,
                missing=(reused_refusal.details or {}).get("names") or (),
                fix="Start the run from the agent's version on the Agents page",
            )
        )
    source_inspection = credentials.get("source_inspection")
    short_circuited = bool(
        source_inspection is not None and source_inspection.has_blocker
    )
    overridden_names: set[str] = set()
    if (
        not short_circuited
        and _credential_reuse_guard_enabled()
        and connected_runtime is not None
        and payload.get("credential_values")
    ):
        from simulate.services.harness_agent_versions import reused_credentials_differ

        submitted_preflight_vals = {
            str(alias): str(secret_value)
            for alias, secret_value in (payload.get("credential_values") or {}).items()
            if secret_value
        }
        if submitted_preflight_vals and reused_credentials_differ(
            organization,
            workspace,
            payload,
            connected_runtime.agent_version_id,
            submitted_preflight_vals,
        ):
            overridden_names = set(submitted_preflight_vals)
            checks.append(
                _check(
                    "connected_agent_values",
                    "Connected agent's credentials",
                    "warn",
                    "Submitted credentials differ from the connected agent's "
                    "stored values; building will create a non-activated "
                    "agent version with these values.",
                    reason_code="credential_values_differ",
                )
            )
    rejected = _rejected_names(
        probe,
        []
        if short_circuited
        else _check_connected_agent_keys(
            connected_runtime, checks, overridden_names=overridden_names
        ),
    )
    if not_ready is not None:
        checks.append(
            _check(
                "version",
                "Agent version is checked",
                "failed",
                not_ready,
                fix="Wait for the version's check to pass, then build again",
                reason_code="version_not_ready",
            )
        )
    if unstored is not None:
        checks.append(
            _check(
                "version",
                "Agent version is checked",
                "failed",
                unstored.message,
                fix=_unbuilt_version_fix(unstored),
                reason_code=unstored.code,
            )
        )
    if legacy_refusal is not None:
        checks.append(
            _check(
                "version",
                "Agent version credentials",
                "failed",
                legacy_refusal.message,
                fix=(
                    "Build from a newer version of this agent, or change the "
                    "credentials in an environment that uses this version to "
                    "save one"
                ),
                reason_code=legacy_refusal.code,
            )
        )
    connected_agent_id = (
        version_definition_id(connected_runtime)
        if connected_runtime is not None
        else None
    )
    prebuild_gate = credentials.get("prebuild_gate")
    missing_env_prompt = credentials.get("missing_env_prompt") or {
        "required": [],
        "either_or_groups": [],
        "optional": [],
        "all_required": [],
        "all_optional": [],
    }
    verdict, warnings, blocks, info_notes = _resolve_preflight_verdict(
        checks,
        probe,
        source_error,
        prebuild_gate,
        rejected,
        missing_env_prompt,
        picked_entry=_picked_entry_text(payload),
    )
    blocked = verdict == "block"
    failed = blocked or any(check["status"] in ("failed", "block") for check in checks)
    missing_required_creds = any(
        check["id"] == "credentials_present"
        and check["status"] in ("warn", "failed", "block")
        for check in checks
    )
    runtime_name, runtime_digest = sandbox_runtime_reference()
    try:
        capacity = configured_capacity(payload)
        parallel_capacity = configured_capacity(
            {
                **payload,
                "scenario_count": max(2, payload.get("scenario_count", 1)),
                "runtime": {**runtime, "parallelism": 2},
            }
        )
    except InsufficientSandboxResourcesError as exc:
        return build_error_envelope(str(exc), status_code=400), 400
    except ValueError as exc:
        return {"detail": str(exc)}, 503

    if sandbox_provider_name() != "daytona" and (
        (capacity.snapshot_name and capacity.snapshot_name != runtime_name)
        or (capacity.snapshot_digest and capacity.snapshot_digest != runtime_digest)
    ):
        return (
            {
                "detail": "configured resource profile does not match the selected sandbox runtime"
            },
            503,
        )
    digest = capacity.snapshot_digest or runtime_digest
    admitted, _clamped = clamp_parallelism(runtime["parallelism"], digest)
    admitted = min(admitted, capacity.parallelism)
    parallel_digest = parallel_capacity.snapshot_digest or runtime_digest
    _, denied_at_2 = clamp_parallelism(2, parallel_digest)
    body = {
        "ready_to_submit": not failed and not missing_required_creds,
        "verdict": verdict,
        "warnings": warnings,
        "blocks": blocks,
        "info_notes": info_notes,
        "missing_env_prompt": missing_env_prompt,
        "prebuild_gate": _public_prebuild_gate(prebuild_gate),
        **({"agent_definition_id": connected_agent_id} if connected_agent_id else {}),
        "state": "failed" if failed else "connected",
        "checks": checks,
        "credentials": credentials["report"],
        "rejected": rejected,
        "credential_files": sorted(
            str(item["environment_name"])
            for item in (credentials["report"].get("requirements") or [])
            if item.get("kind") == "file" and item.get("environment_name")
        ),
        "parallelism_enabled": not denied_at_2 and parallel_capacity.parallelism > 1,
        "effective_parallelism": admitted,
        "resource_profile": {
            "name": capacity.name,
            "cpu_units": capacity.cpu_units,
            "memory_mb": capacity.memory_mb,
            "disk_gb": capacity.disk_gb,
        },
        "snapshot": {
            "name": capacity.snapshot_name or runtime_name or None,
            "digest": digest or None,
            "engines": HOSTED_ENGINE_CATALOG,
            "runtimes": HOSTED_RUNTIME_CATALOG,
        },
        **(
            {
                "elapsed_ms": max(
                    0, int((time.monotonic() - preflight_started) * 1000)
                ),
                **(
                    {
                        "source": {
                            "languages": sorted(source_inspection.languages),
                            "candidates": (
                                list(source_inspection.subfolder_candidates)
                                if getattr(
                                    settings,
                                    "HARNESS_SOURCE_SUBFOLDER_ENABLED",
                                    False,
                                )
                                else []
                            ),
                            "entrypoint_candidates": list(
                                source_inspection.entrypoint_candidates
                            ),
                            "python_extras": list(source_inspection.python_extras),
                        }
                    }
                    if source_inspection is not None
                    else {}
                ),
            }
            if _source_inspection_enabled()
            else {}
        ),
    }
    if source_error is not None:
        return {**source_error.as_dict(), **body}, source_error.status_code
    return body, 200


def admit_design_payload(
    organization,
    workspace,
    payload: dict[str, Any],
    idempotency_key: str,
    *,
    base_url: str | None = None,
    on_create_review: Callable[[Any, dict[str, Any]], None] | None = None,
) -> tuple[Any, bool, str]:
    """Shared request-free design admission used by HTTP views and certification.

    Returns ``(job, awaiting_review, base_url)``. Refuses before creating a job
    if the public callback base URL is missing.
    """
    from simulate.services.harness_agent_versions import advisory_xact_lock
    from simulate.services.harness_designs import AWAITING_REVIEW
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.services.hosted_harness import (
        create_hosted_job,
        idempotency_lock_name,
    )
    from simulate.services.hosted_harness_ingress import _public_base_url

    resolved_base_url = base_url if base_url is not None else _public_base_url()
    metadata = payload.get("metadata") or {}
    needs_review = bool(
        metadata.get("design_source_selection")
        and not metadata.get("design_source_pin")
    )
    if needs_review:
        with transaction.atomic():
            advisory_xact_lock(idempotency_lock_name(organization, idempotency_key))
            job, created = create_hosted_job(
                organization,
                payload,
                idempotency_key=idempotency_key,
                workspace=workspace,
            )
            if created:
                job.current_stage = AWAITING_REVIEW
                job.save(update_fields=["current_stage", "updated_at"])
                if on_create_review is not None:
                    on_create_review(job, metadata["design_source_selection"])
                job.refresh_from_db()
        return job, True, resolved_base_url

    require_harness_authoring(str(organization.id))
    with transaction.atomic():
        advisory_xact_lock(idempotency_lock_name(organization, idempotency_key))
        job, _created = create_hosted_job(
            organization,
            payload,
            idempotency_key=idempotency_key,
            workspace=workspace,
        )
    return job, False, resolved_base_url


def admit_design_job(
    organization,
    workspace,
    *,
    name: str,
    requirements: str,
    idempotency_key: str,
    modality: str | None = None,
    personal_data_mode: str | None = None,
    template_suite_id: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> tuple[Any, bool]:
    """Request-free environment design admission shared with certification."""
    from simulate.services.harness_designs import design_payload
    from simulate.services.harness_releases import visible_suite

    template_suite = (
        visible_suite(organization, template_suite_id, workspace)
        if template_suite_id
        else None
    )
    payload = design_payload(
        organization,
        name=name,
        requirements=requirements,
        personal_data_mode=personal_data_mode,
        modality=modality,
        template_suite=template_suite,
        workspace_id=getattr(workspace, "id", None),
    )
    if extra_metadata:
        payload["metadata"] = {**(payload.get("metadata") or {}), **extra_metadata}
    job, awaiting_review, _base_url = admit_design_payload(
        organization,
        workspace,
        payload,
        idempotency_key,
    )
    return job, not awaiting_review


def admit_customization_job(
    organization,
    workspace,
    *,
    suite_id: str,
    name: str,
    change: str,
    idempotency_key: str,
    base_url: str | None = None,
    source_selection: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    request_digest: str | None = None,
    on_source_selection_check: Callable[[], None] | None = None,
    on_create_review: Callable[[Any, dict[str, Any]], None] | None = None,
) -> tuple[Any, bool]:
    """Request-free ready-environment customization admission shared by HTTP and certification.

    Returns ``(job, awaiting_review)``.
    """
    from simulate.services.harness_agent_versions import advisory_xact_lock
    from simulate.services.harness_designs import AWAITING_REVIEW
    from simulate.services.harness_releases import (
        customization_payload,
        visible_suite,
    )
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.services.hosted_harness import (
        create_hosted_job,
        find_replayed_job,
        idempotency_lock_name,
    )
    from simulate.services.hosted_harness_ingress import _public_base_url

    if base_url is None:
        _public_base_url()

    if request_digest is not None:
        replayed = find_replayed_job(
            organization,
            {},
            idempotency_key=idempotency_key,
            workspace=workspace,
            request_digest=request_digest,
        )
        if replayed is not None:
            replayed_meta = (replayed.payload or {}).get("metadata") or {}
            awaiting = bool(
                replayed_meta.get("design_source_selection")
                and not replayed_meta.get("design_source_pin")
            )
            return replayed, awaiting

    if source_selection and on_source_selection_check is not None:
        on_source_selection_check()

    payload = customization_payload(
        organization,
        suite=visible_suite(organization, suite_id, workspace),
        name=name,
        change=change,
        idempotency_key=idempotency_key,
        source_selection=source_selection,
        workspace_id=getattr(workspace, "id", None),
    )
    if extra_metadata:
        payload["metadata"] = {**(payload.get("metadata") or {}), **extra_metadata}

    if not source_selection:
        require_harness_authoring(str(organization.id))

    digest = request_digest or canonical_digest(payload)
    with transaction.atomic():
        # A same-key create waits here and then replays the first's job.
        advisory_xact_lock(idempotency_lock_name(organization, idempotency_key))
        job, created = create_hosted_job(
            organization,
            payload,
            idempotency_key=idempotency_key,
            workspace=workspace,
            on_create=None,
            request_digest=digest,
        )
        if created and (
            selection := (payload.get("metadata") or {}).get("design_source_selection")
        ):
            job.current_stage = AWAITING_REVIEW
            job.save(update_fields=["current_stage", "updated_at"])
            if on_create_review is not None:
                on_create_review(job, selection)
            job.refresh_from_db()

    job_meta = (job.payload or {}).get("metadata") or {}
    awaiting = bool(
        job_meta.get("design_source_selection")
        and not job_meta.get("design_source_pin")
    )
    return job, awaiting


class HostedHarnessProvider:
    """Persist jobs and drive the configured managed sandbox through Temporal."""

    name = "hosted"

    def create(self, request) -> Response:
        organization = request_organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        idempotency_key = request.headers.get("Idempotency-Key", "").strip()
        if not idempotency_key:
            return Response(
                {"detail": "Idempotency-Key header is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # The job stores the key as sent, so one too long to store is refused here
        # rather than failing the insert as a scheduler outage.
        key_limit = HostedHarnessJob._meta.get_field("idempotency_key").max_length
        if key_limit is not None and len(idempotency_key) > key_limit:
            detail = f"Idempotency-Key header must be at most {key_limit} characters"
            return Response(
                build_error_envelope(detail, status_code=400),
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._submit(
            request, organization, request.validated_data, idempotency_key
        )

    def create_adaptation(self, request) -> Response:
        """Start adapting an agent to a release suite (contract §7.5): a hosted job like any
        other, whose payload carries `metadata.adaptation`."""
        from simulate.services.harness_agent_versions import _require_ready
        from simulate.services.harness_fit import (
            is_chat_endpoint_agent,
            resolved_pairing,
        )
        from simulate.services.harness_releases import (
            _run_measurable,
            adaptation_payload,
            composition_of,
            connect_target,
            is_public_benchmark_suite,
            organization_agent_version,
            refuse_pending_connect,
            resolve_adaptation_agent,
            visible_suite,
        )
        from simulate.services.hosted_harness import (
            HostedHarnessError,
            find_replayed_job,
        )
        from simulate.services.public_benchmarks import (
            create_public_benchmark_adaptation,
        )

        organization = request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Organization not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        data = request.validated_data
        workspace = request_workspace(request)
        agent = request.data.get("agent")
        # What the client asked for, not what it resolves to: the suggested pairing may be
        # another by the time the same request is sent again.
        request_digest = canonical_digest(
            json.loads(json.dumps({**data, "agent": agent}, default=str))
        )
        try:
            replayed = find_replayed_job(
                organization,
                {},
                idempotency_key=data["idempotency_key"],
                workspace=workspace,
                request_digest=request_digest,
            )
            if replayed is not None:
                if (
                    replayed.state == HostedHarnessJob.State.COMPLETED
                    and composition_of(replayed) is not None
                ):
                    if data.get("mode") == "run":
                        result = (replayed.payload.get("metadata") or {}).get(
                            "adaptation_result"
                        ) or {}
                        if not ({"run", "run_failure"} & set(result)):
                            replayed = _run_measurable(replayed, str(replayed.id))
                    return Response(
                        serialize_job(replayed), status=status.HTTP_202_ACCEPTED
                    )
                return self._dispatch(request, replayed)
            agent_version = organization_agent_version(
                organization, workspace, data["agent_version_id"], for_adaptation=True
            )
            _require_ready(getattr(agent_version, "harness_runtime", None))
            target = None
            if data.get("environment_id"):
                target = self._job(request, data["environment_id"])
                suite = connect_target(target, data.get("suite_id"))
                refuse_pending_connect(target)
            else:
                suite = visible_suite(organization, data["suite_id"], workspace)
            if is_public_benchmark_suite(suite):
                composition = create_public_benchmark_adaptation(
                    organization,
                    workspace,
                    suite=suite,
                    agent_version=agent_version,
                    name=data["name"],
                    idempotency_key=data["idempotency_key"],
                    request_digest=request_digest,
                    agent=agent,
                    credential_values=data.get("credential_values"),
                    parallelism=data.get("parallelism"),
                    mode=data.get("mode", "review"),
                    user=request.user,
                )
                return Response(
                    serialize_job(composition), status=status.HTTP_202_ACCEPTED
                )
            from simulate.services.ready_agent_reading import (
                ensure_ready_agent_contract,
            )

            ensure_ready_agent_contract(agent_version)
            resolved_secrets = resolve_adaptation_agent(
                organization,
                agent_version,
                agent=agent,
                credential_values=data.get("credential_values"),
                # A self-hosted chat endpoint has no tools of its own; the world's
                # tools stay unpaired and it is reached through its URL.
                allow_empty_tools=is_chat_endpoint_agent(agent_version),
            )
            secret_values = resolved_secrets.secret_values
            payload = adaptation_payload(
                organization,
                suite=suite,
                # Re-validated as a hosted job agent; the request serializer only shapes it.
                agent=resolved_secrets.agent,
                agent_version=agent_version,
                name=data["name"],
                parallelism=data.get("parallelism"),
                # Checked and completed here, so the design the person reviewed, the one the
                # job stores and the one the binding is held to are the same map.
                pairing=resolved_pairing(
                    suite,
                    agent_version,
                    data.get("pairing"),
                    agent=resolved_secrets.read,
                ),
                mode=data.get("mode", "review"),
                secret_values=secret_values,
                target=target,
                source=resolved_secrets.source,
                code_agent=resolved_secrets.code_agent,
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return self._submit(
            request,
            organization,
            payload,
            data["idempotency_key"],
            request_digest=request_digest,
        )

    def create_customization(self, request) -> Response:
        """Build a private copy of a ready environment with the person's change: a hosted job
        whose builder starts from the ready world (`metadata.design.template`). It needs no
        customer agent. Optional sources use the same scoped review and approval as a new design."""
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url

        organization = request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Organization not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        data = request.validated_data
        workspace = request_workspace(request)
        idempotency_key = data["idempotency_key"]
        request_digest = canonical_digest(json.loads(json.dumps(data, default=str)))

        def _check_source_scope() -> None:
            from simulate.services.harness_source_reviews import require_source_scope

            require_source_scope(request, write=True)

        def _create_review(job: HostedHarnessJob, selection: dict[str, Any]) -> None:
            from simulate.services.harness_source_reviews import create_review

            create_review(
                request,
                scope={"kind": "design", "id": str(job.id)},
                idempotency_key="design-selection",
                document_ids=selection["document_ids"],
                document_purposes=selection["document_purposes"],
                knowledge_base=selection["knowledge_base"],
            )

        try:
            # Refused before a job exists: its sandbox could not call back.
            base_url = _public_base_url(request)
            job, awaiting_review = admit_customization_job(
                organization,
                workspace,
                suite_id=data["suite_id"],
                name=data["name"],
                change=data["change"],
                idempotency_key=idempotency_key,
                base_url=base_url,
                source_selection=data.get("source_selection"),
                request_digest=request_digest,
                on_source_selection_check=_check_source_scope,
                on_create_review=_create_review,
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except DatabaseError as exc:
            logger.warning(
                "harness_customize_failed org=%s error=%s",
                organization.id,
                type(exc).__name__,
            )
            return Response(
                build_error_envelope(
                    "Hosted harness scheduler is unavailable",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                ),
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            response = _usage_limit_response(exc)
            if response is not None:
                return response
            raise
        if awaiting_review:
            from simulate.services.harness_failure_attribution import viewer_audience

            return Response(
                serialize_job(job, audience=viewer_audience(request)),
                status=status.HTTP_202_ACCEPTED,
            )
        return self._dispatch(request, job)

    def continue_customization(self, request, job_id) -> Response:
        """Start a parked copy again from its stored workspace; one already continuing is
        answered as it is."""
        from simulate.services.harness_releases import (
            continuable_customization,
            continue_customization,
            customization_of,
            resuming_customization,
        )
        from simulate.services.harness_usage import require_harness_authoring
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = self._job(request, job_id)
        if job is None or job.deleted or customization_of(job) is None:
            return Response(
                build_error_envelope(
                    "copy not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            # Refused before the copy is queued again: its sandbox could not call back.
            _public_base_url(request)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        resumable = continuable_customization(job)
        if resumable:
            try:
                require_harness_authoring(str(job.organization_id))
            except Exception as exc:
                response = _usage_limit_response(exc)
                if response is not None:
                    return response
                raise
        try:
            if resumable:
                _refuse_while_workflow_exits(job)
            job, queued = continue_customization(job)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        if not queued and not resuming_customization(job):
            from simulate.services.harness_failure_attribution import viewer_audience

            return Response(
                serialize_job(job, audience=viewer_audience(request)),
                status=status.HTTP_202_ACCEPTED,
            )
        # Starting again is idempotent, so pressing Continue on a copy already queued to resume
        # starts it if an earlier start found nothing to run it.
        return self._dispatch(request, job)

    def create_design(self, request) -> Response:
        """Start designing an environment (contract §7.9): a hosted job whose payload carries
        `metadata.design`, from requirements and optionally a root template and documents."""
        from simulate.models import HarnessDesignDocument
        from simulate.services.harness_designs import design_payload
        from simulate.services.harness_releases import visible_suite
        from simulate.services.hosted_harness import HostedHarnessError

        organization = request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Organization not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        data = request.validated_data
        try:
            selection = data.get("source_selection")
            document_ids = data.get("document_ids")
            # Audio is never captured for review, so an audio-only upload skips it.
            audio_only = bool(document_ids) and not (
                HarnessDesignDocument.no_workspace_objects.filter(
                    organization=organization, id__in=document_ids, deleted=False
                )
                .exclude(content_type__startswith="audio/")
                .exists()
            )
            if not selection and document_ids and not audio_only:
                selection = {
                    "document_ids": data["document_ids"],
                    "document_purposes": {},
                    "knowledge_base": [],
                }
            if selection:
                from simulate.services.harness_source_reviews import (
                    require_source_scope,
                )

                require_source_scope(request, write=True)
            payload = design_payload(
                organization,
                name=data["name"],
                requirements=data["requirements"],
                personal_data_mode=data.get("personal_data_mode"),
                modality=data.get("modality"),
                template_suite=(
                    visible_suite(
                        organization,
                        data["template_suite_id"],
                        request_workspace(request),
                    )
                    if data.get("template_suite_id")
                    else None
                ),
                source_selection=selection,
                document_ids=document_ids if audio_only and not selection else None,
                target_table=data.get("target_table"),
                workspace_id=getattr(request_workspace(request), "id", None),
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return self._submit_design(
            request, organization, payload, data["idempotency_key"]
        )

    def create_image_world_design(self, request, inspection) -> Response:
        """Start a hosted design job from a reviewed `HarnessImageWorldInspection`."""
        from simulate.models import HostedHarnessJob
        from simulate.services.harness_image_worlds import (
            bind_image_world_build,
            claim_image_world_build,
            release_image_world_claim,
        )
        from simulate.services.hosted_harness import HostedHarnessError

        organization = request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Organization not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            build = claim_image_world_build(
                inspection,
                name=request.validated_data.get("name"),
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        if build.existing_job is not None:
            from simulate.services.harness_failure_attribution import viewer_audience

            return Response(
                serialize_job(build.existing_job, audience=viewer_audience(request)),
                status=status.HTTP_202_ACCEPTED,
            )
        if build.payload is None:
            release_image_world_claim(inspection)
            return Response(
                build_error_envelope(
                    "Container image build payload was not prepared.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    code="build_payload_missing",
                ),
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        try:
            response = self._submit_design(
                request, organization, build.payload, build.idempotency_key
            )
        except Exception:
            release_image_world_claim(inspection)
            raise
        if response.status_code != status.HTTP_202_ACCEPTED:
            release_image_world_claim(inspection)
            return response
        job_id = (response.data.get("job") or {}).get("job_id")
        if job_id:
            job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
            bind_image_world_build(inspection, job)
        return response

    def continue_design(self, request, pk) -> Response:
        """Continue a design that stopped at an unanswered question or out of time, from its
        last checkpoint, as a new design job."""
        from simulate.models import HostedHarnessJob
        from simulate.services.harness_designs import continued_payload
        from simulate.services.harness_image_worlds import (
            bind_image_world_build,
            reclaim_image_world_build,
            release_image_world_claim,
        )
        from simulate.services.hosted_harness import HostedHarnessError

        organization = request_organization(request)
        job = self._job(request, pk)
        if organization is None or job is None:
            return Response(
                build_error_envelope(
                    "Design not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            payload = continued_payload(organization, job)
            claimed_inspection = reclaim_image_world_build(job)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        try:
            response = self._submit_design(
                request,
                organization,
                payload,
                request.validated_data["idempotency_key"],
            )
        except Exception:
            if claimed_inspection is not None:
                release_image_world_claim(claimed_inspection)
            raise
        if claimed_inspection is not None:
            if response.status_code != status.HTTP_202_ACCEPTED:
                release_image_world_claim(claimed_inspection)
            else:
                new_job_id = (response.data.get("job") or {}).get("job_id")
                if new_job_id:
                    new_job = HostedHarnessJob.no_workspace_objects.get(id=new_job_id)
                    bind_image_world_build(claimed_inspection, new_job)
        return response

    def upload_design_document(self, request) -> Response:
        """Store one document for a design (contract §7.9); it is parsed only in the sandbox."""
        from simulate.services.harness_designs import (
            DOCUMENT_MAX_BYTES,
            serialize_document,
            store_design_document,
        )
        from simulate.services.harness_source_reviews import require_source_scope
        from simulate.services.hosted_harness import HostedHarnessError

        require_source_scope(request, write=True)

        # Refused on its declared length, before Django buffers the body.
        try:
            declared = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            declared = 0
        if declared > DOCUMENT_MAX_BYTES + 1024 * 1024:
            return Response(
                build_error_envelope(
                    "a document may be at most 25 MB",
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    code="document_too_large",
                ),
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        organization = request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Organization not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        upload = request.FILES.get("file")
        if upload is None or len(request.FILES.getlist("file")) != 1:
            return Response(
                build_error_envelope(
                    "upload exactly one file as `file`",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size > DOCUMENT_MAX_BYTES:
            return Response(
                build_error_envelope(
                    "a document may be at most 25 MB",
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    code="document_too_large",
                ),
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        try:
            document = store_design_document(
                organization,
                request_workspace(request),
                request.user,
                name=upload.name,
                body=upload.read(),
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(serialize_document(document), status=status.HTTP_201_CREATED)

    def _submit_design(
        self, request, organization, payload: dict, idempotency_key: str
    ) -> Response:
        """Admit a design: its authoring is the only usage it meters before it runs."""
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url
        from simulate.temporal.client import start_hosted_harness_gateway_workflow

        def _create_review(job: HostedHarnessJob, selection: dict[str, Any]) -> None:
            from simulate.services.harness_source_reviews import create_review

            scope = {"kind": "design", "id": str(job.id)}
            if selection.get("target_table"):
                scope["target_table"] = selection["target_table"]
            create_review(
                request,
                scope=scope,
                idempotency_key="design-selection",
                **{
                    key: selection[key]
                    for key in (
                        "document_ids",
                        "document_purposes",
                        "knowledge_base",
                    )
                },
            )

        try:
            # Refused before a job exists: its sandbox could not call back.
            base_url = _public_base_url(request)
            job, awaiting_review, resolved_base_url = admit_design_payload(
                organization,
                request_workspace(request),
                payload,
                idempotency_key,
                base_url=base_url,
                on_create_review=_create_review,
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except (DatabaseError, OSError, RuntimeError, TemporalError):
            return Response(
                build_error_envelope(
                    "Hosted harness scheduler is unavailable",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                ),
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            response = _usage_limit_response(exc)
            if response is not None:
                return response
            raise
        if awaiting_review:
            from simulate.services.harness_failure_attribution import viewer_audience

            return Response(
                serialize_job(job, audience=viewer_audience(request)),
                status=status.HTTP_202_ACCEPTED,
            )
        try:
            retry_cfg = job.payload["retry"]
            start_hosted_harness_gateway_workflow(
                str(job.id),
                resolved_base_url,
                retry_cfg["max_infrastructure_attempts"],
                retry_cfg["initial_backoff_seconds"],
                retry_cfg["max_backoff_seconds"],
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except (DatabaseError, OSError, RuntimeError, TemporalError):
            return Response(
                build_error_envelope(
                    "Hosted harness scheduler is unavailable",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                ),
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(
            serialize_job(job, audience=viewer_audience(request)),
            status=status.HTTP_202_ACCEPTED,
        )

    def _submit(
        self,
        request,
        organization,
        payload: dict,
        idempotency_key: str,
        *,
        request_digest: str | None = None,
    ) -> Response:
        """Admit one validated hosted job payload and start its gateway workflow.
        `request_digest` is of the client's request, when the payload resolves more than it."""
        from simulate.services.harness_design_review import design_review_pending
        from simulate.services.harness_held_builds import (
            held_version_id,
            release_held_build,
        )
        from simulate.services.hosted_harness import (
            HostedHarnessError,
            SchedulerUnavailable,
        )
        from simulate.services.hosted_harness_ingress import _public_base_url

        # Taken out first: values never reach the checks, the digest or the job.
        secret_values = payload.pop("credential_values", None) or {}
        form_required_names = payload.pop("required_env_names", None) or []
        form_required_choices = payload.pop("required_env_choices", None) or []
        hold_until_checked = payload.pop("hold_until_checked", False) is True
        if test_focus := payload.pop("test_focus", None):
            payload["metadata"]["test_focus"] = test_focus
        build_options = (payload.get("source") or {}).pop("build_options", None)
        if build_options is not None:
            from types import SimpleNamespace

            from simulate.services.harness_build_overrides import (
                declared_python_extras_from_archive,
                validate_overrides,
            )

            try:
                overrides = validate_overrides(build_options)
                if overrides.get("python_extras"):
                    src = payload.get("source") or {}
                    archive_bytes: bytes | None = None
                    if src.get("kind") in {"archive", "bundle"} and src.get(
                        "archive_artifact_id"
                    ):
                        from simulate.services.hosted_harness_gateway import (
                            load_source_archive,
                        )

                        archive_bytes = load_source_archive(
                            organization.id, src["archive_artifact_id"]
                        )
                    elif (
                        src.get("kind") == "github"
                        and src.get("repository")
                        and src.get("commit_sha")
                    ):
                        from simulate.services.hosted_harness_gateway import (
                            stored_commit_archive,
                        )

                        archive_bytes = stored_commit_archive(
                            organization_id=organization.id,
                            workspace_id=getattr(
                                request_workspace(request), "id", None
                            ),
                            repository=str(src["repository"]),
                            commit_sha=str(src["commit_sha"]).lower(),
                        )
                    if archive_bytes is not None:
                        declared = declared_python_extras_from_archive(
                            archive_bytes, subfolder=src.get("subfolder")
                        )
                        overrides = validate_overrides(
                            build_options, SimpleNamespace(python_extras=declared)
                        )
            except HostedHarnessError as exc:
                return Response(exc.as_dict(), status=exc.status_code)
            if overrides:
                payload["metadata"] = {
                    **(payload.get("metadata") or {}),
                    "build_overrides": overrides,
                }
        selection = payload.pop("source_selection", None)
        if selection is not None:
            from simulate.services.harness_source_reviews import require_source_scope

            require_source_scope(request, write=True)
            if not selection.get("document_ids") and not selection.get(
                "knowledge_base"
            ):
                return Response(
                    build_error_envelope(
                        "Choose files or organization knowledge.", status_code=422
                    ),
                    status=422,
                )
            payload["metadata"]["build_source_selection"] = json.loads(
                json.dumps(selection, default=str)
            )
        # Refused before a job exists: its sandbox could not call back.
        try:
            base_url = _public_base_url(request)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        select_sources = None
        if selection is not None:

            def select_sources(job: HostedHarnessJob) -> None:
                from simulate.services.harness_source_reviews import create_review

                create_review(
                    request,
                    scope={"kind": "build_job", "id": str(job.id)},
                    idempotency_key="build-selection",
                    **selection,
                )

        try:
            job, _created = admit_hosted_job(
                organization,
                request_workspace(request),
                request.user,
                payload,
                idempotency_key,
                base_url,
                secret_values=secret_values,
                request_digest=request_digest,
                select_sources=select_sources,
                form_required_names=form_required_names,
                form_required_choices=form_required_choices,
                hold_until_checked=hold_until_checked,
            )
        except SchedulerUnavailable:
            return Response(
                {"detail": "Hosted harness scheduler is unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except Exception as exc:
            response = _usage_limit_response(exc)
            if response is not None:
                return response
            raise
        if selection or design_review_pending(job):
            from simulate.services.harness_failure_attribution import viewer_audience

            return Response(
                serialize_job(job, audience=viewer_audience(request)),
                status=status.HTTP_202_ACCEPTED,
            )
        if held_version_id(job) is not None:
            from simulate.services.harness_failure_attribution import viewer_audience

            # The check may have settled before the build was stored.
            release_held_build(job.id)
            job.refresh_from_db()
            return Response(
                serialize_job(job, audience=viewer_audience(request)),
                status=status.HTTP_202_ACCEPTED,
            )
        return self._dispatch(request, job)

    def _dispatch(self, request, job: HostedHarnessJob) -> Response:
        """Start a job's gateway workflow, or join the one running, and answer the job."""
        from simulate.services.harness_design_review import design_unapproved
        from simulate.services.harness_failure_attribution import viewer_audience
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url
        from simulate.temporal.client import start_hosted_harness_gateway_workflow

        audience = viewer_audience(request)
        if job.state == HostedHarnessJob.State.RECEIVED or design_unapproved(job):
            return Response(
                serialize_job(job, audience=audience), status=status.HTTP_202_ACCEPTED
            )
        try:
            base_url = _public_base_url(request)
            retry_cfg = job.payload["retry"]
            start_hosted_harness_gateway_workflow(
                str(job.id),
                base_url,
                retry_cfg["max_infrastructure_attempts"],
                retry_cfg["initial_backoff_seconds"],
                retry_cfg["max_backoff_seconds"],
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except Exception:
            return Response(
                {"detail": "Hosted harness scheduler is unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(
            serialize_job(job, audience=audience), status=status.HTTP_202_ACCEPTED
        )

    def list(self, request) -> Response:
        from simulate.services.harness_releases import list_with_world_preview_cache
        from simulate.services.harness_usage import builder_turn_credit_totals

        organization = request_organization(request)
        workspace = request_workspace(request)
        jobs = HostedHarnessJob.no_workspace_objects.filter(
            user_runs(), organization=organization, workspace=workspace
        ).order_by("-created_at", "-id")
        params = getattr(request, "query_params", {})
        if "page_size" in params or "cursor" in params:
            try:
                size = int(params.get("page_size", 100))
                if not 1 <= size <= 100:
                    raise ValueError
            except (TypeError, ValueError):
                return Response(
                    build_error_envelope(
                        "page_size must be 1 to 100",
                        status_code=status.HTTP_400_BAD_REQUEST,
                        code="invalid_page_size",
                    ),
                    status=status.HTTP_400_BAD_REQUEST,
                )
            salt = f"hosted-job-inventory:{getattr(organization, 'pk', None)}:{getattr(workspace, 'pk', None)}"
            if "cursor" in request.query_params:
                try:
                    created, pk = signing.loads(
                        request.query_params["cursor"], salt=salt
                    )
                except signing.BadSignature:
                    return Response(
                        build_error_envelope(
                            "Invalid job cursor",
                            status_code=status.HTTP_400_BAD_REQUEST,
                            code="invalid_cursor",
                        ),
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                jobs = jobs.filter(
                    Q(created_at__lt=created) | Q(created_at=created, pk__lt=pk)
                )
            rows = list(
                jobs.values(
                    "id",
                    "run_id",
                    "name",
                    "state",
                    "current_stage",
                    "created_at",
                    "scenario_count",
                    "completed_count",
                    "failed_count",
                )[: size + 1]
            )
            next_cursor = None
            if len(rows) > size:
                rows.pop()
                last = rows[-1]
                next_cursor = signing.dumps(
                    (last["created_at"].isoformat(), str(last["id"])), salt=salt
                )
            return Response({"results": rows, "next_cursor": next_cursor})
        job_list = list_with_world_preview_cache(jobs, limit=100)
        turn_totals = builder_turn_credit_totals([job.id for job in job_list])
        source_reviews = _source_reviews_for_jobs(job_list)
        from simulate.services.harness_failure_attribution import viewer_audience

        audience = viewer_audience(request)
        return Response(
            [
                serialize_job(
                    job,
                    turn_totals=turn_totals,
                    audience=audience,
                    source_review=source_reviews.get(job.id),
                )
                for job in job_list
            ]
        )

    def preflight(self, request) -> Response:
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url

        try:
            base_url = _public_base_url(request)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        body, status_code = preflight_payload(
            request_organization(request),
            request_workspace(request),
            request.validated_data,
            base_url,
        )
        return Response(body, status=status_code)

    def retrieve(self, request, pk) -> Response:
        from simulate.selectors.held_back import coding_agent_key, verify_result

        job = self._job(request, pk, preview_cache=True)
        if job is not None and job.verify_of_id is not None:
            # A verify run reads as its counts only, as the environment's verify read
            # gives them; a coding agent key does not read it at all.
            if coding_agent_key(request) is None:
                counts = Response(verify_result(job))
                setattr(counts, "counts_only", True)  # noqa: B010 - read by the view
                return counts
            job = None
        if job is None:
            return Response(
                {"detail": "Hosted harness job not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        query = getattr(request, "validated_query_data", None) or {}
        from simulate.selectors.held_back import coding_agent_key
        from simulate.services.harness_failure_attribution import viewer_audience

        # Coding-agent reads are projected by views/harness_job.py via coding_agent_run(),
        # which needs the structured failure dict to emit its fixed-copy contract.
        audience = (
            "staff"
            if coding_agent_key(request) is not None
            else viewer_audience(request)
        )
        return Response(
            serialize_job(
                job,
                events_after=query.get("events_after"),
                audience=audience,
            )
        )

    def conversation_history(self, request, pk) -> Response:
        """The builder chat's messages or events before a sequence, for reading back past a job read's window."""
        from simulate.services.hosted_harness_conversation import (
            MessageNotInConversation,
            conversation_history,
        )

        job = _per_case_readable(self._job(request, pk))
        conversation = (
            HostedHarnessConversation.no_workspace_objects.filter(job=job).first()
            if job is not None
            else None
        )
        if conversation is None:
            return Response(
                build_error_envelope(
                    "Hosted harness conversation not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        query = request.validated_query_data
        from simulate.services.harness_failure_attribution import viewer_audience

        try:
            page = conversation_history(
                conversation,
                kind=query["kind"],
                before=query.get("before"),
                around=query.get("around"),
                audience=viewer_audience(request),
            )
        except MessageNotInConversation:
            return Response(
                build_error_envelope(
                    "Message not found in this builder chat",
                    status_code=status.HTTP_404_NOT_FOUND,
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(page)

    def run(self, request, pk) -> Response:
        """Create and dispatch one immutable selected-scenario simulation Run."""

        from simulate.constants.live_view import RunSubmitOutcomeCode
        from simulate.selectors.held_back import (
            coding_agent_key,
            refusal_body,
            refuse_coding_agent_split,
        )
        from simulate.services.harness_submit import (
            RUN_NOT_CREATED_DETAIL,
            classify_dispatch_error,
            delete_unstarted_run,
        )
        from simulate.services.harness_verify import require_default_suite
        from simulate.services.harness_versioning.run_warnings import created_run
        from simulate.services.hosted_harness import (
            HostedHarnessError,
            VersionPicks,
            create_selected_harness_run,
            fail_unscheduled_run,
            requeue_unscheduled_run,
        )
        from simulate.services.hosted_harness_ingress import _public_base_url
        from simulate.services.live_view_flag import live_view_enabled
        from simulate.temporal.client import start_hosted_harness_gateway_workflow

        environment = self._job(request, pk)
        if environment is None:
            return Response(
                {"detail": "Hosted harness environment not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        idempotency_key = request.headers.get("Idempotency-Key", "").strip()
        if not idempotency_key:
            return Response(
                {"detail": "Idempotency-Key header is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from simulate.services.harness_usage import require_harness_call_usage
        from simulate.services.run_limit_unit import refuse_limit_from_outdated_page

        try:
            require_harness_call_usage(environment)
        except Exception as exc:
            response = _usage_limit_response(exc)
            if response is not None:
                return response
            raise

        def _marked_scheduler_unavailable(run: HostedHarnessJob) -> bool:
            if fail_unscheduled_run(run):
                return True
            run.refresh_from_db()
            return (
                run.state == HostedHarnessJob.State.FAILED
                and (run.failure or {}).get("code") == "scheduler_unavailable"
            )

        def _scheduler_unavailable_response() -> Response:
            return Response(
                {"detail": "Hosted harness scheduler is unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        coder = coding_agent_key(request)
        split = request.validated_data.get("split")
        child: HostedHarnessJob | None = None
        created = False
        requeued = None
        try:
            refuse_limit_from_outdated_page(
                request, request.validated_data.get("max_credits")
            )
            # Refused before a Run exists: its sandbox could not call back.
            base_url = _public_base_url(request)
            refuse_coding_agent_split(request, split)
            # The cases a coding agent may not run, chosen before its first run; it runs
            # only the default suite.
            hidden = (
                require_default_suite(
                    environment, request.validated_data.get("suite_version_id")
                ).scenario_keys
                if coder is not None
                else ()
            )
            picks = VersionPicks(
                agent_version_id=request.validated_data.get("agent_version_id"),
                environment_version_id=request.validated_data.get(
                    "environment_version_id"
                ),
                suite_version_id=request.validated_data.get("suite_version_id"),
            )
            rerun_of = None
            trials = request.validated_data["trials"]
            if (
                source_run_id := request.validated_data.get("source_run_id")
            ) is not None:
                rerun_of = _source_run(environment, source_run_id)
                if not request.validated_data.get("trials_given", True):
                    trials = (
                        rerun_of.test_execution.trials if rerun_of.test_execution else 1
                    )
            from simulate.services.hosted_harness import (
                all_run_keys,
                exclude_from_suite,
            )

            def every_key() -> list[str]:
                return all_run_keys(environment, picks=picks, hidden=hidden)

            named = exclude_from_suite(
                request.validated_data.get("exclude_scenario_ids"),
                include=request.validated_data.get("scenario_ids"),
                split=split,
                suite=every_key,
            )
            if named is not None:
                scenario_keys = list(named)
            elif split is not None:
                # A split's scenarios are its lock's: the run resolves them.
                scenario_keys = []
            elif rerun_of is not None:
                scenario_keys = _rerun_keys(
                    rerun_of, request.validated_data["only"], hidden=hidden
                )
            else:
                # Run all: resolved here, then planned and checked as a list.
                scenario_keys = every_key()
            child, created = create_selected_harness_run(
                environment,
                scenario_keys=scenario_keys,
                split=split,
                trials=trials,
                idempotency_key=idempotency_key,
                rerun_of=rerun_of,
                seed=request.validated_data.get("seed"),
                picks=picks,
                coding_agent_key_id=str(coder.id) if coder is not None else None,
                max_credits=request.validated_data.get("max_credits"),
                apply_policy=True,
                persona_id=request.validated_data.get("persona_id"),
            )
            if not created:
                requeued = requeue_unscheduled_run(child)
                if requeued is not None:
                    child = requeued

        except HostedHarnessError as exc:
            return Response(refusal_body(exc, request), status=exc.status_code)
        except Exception:
            if live_view_enabled(org=environment.organization):
                raise
            logger.exception(
                "selected harness Run dispatch failed environment=%s", environment.id
            )
            if child is None or _marked_scheduler_unavailable(child):
                return _scheduler_unavailable_response()

        unconfirmed: dict[str, str] = {}
        if _should_dispatch_run_replay(created, requeued, child):
            retry_cfg = child.payload["retry"]
            try:
                start_hosted_harness_gateway_workflow(
                    str(child.id),
                    base_url,
                    retry_cfg["max_infrastructure_attempts"],
                    retry_cfg["initial_backoff_seconds"],
                    retry_cfg["max_backoff_seconds"],
                )
            except Exception as exc:
                logger.exception(
                    "selected harness Run dispatch failed environment=%s job=%s",
                    environment.id,
                    child.id,
                )
                if not live_view_enabled(org=environment.organization):
                    if _marked_scheduler_unavailable(child):
                        return _scheduler_unavailable_response()
                else:
                    outcome = classify_dispatch_error(exc)
                    if outcome == RunSubmitOutcomeCode.RUN_NOT_CREATED:
                        run_not_created = (
                            delete_unstarted_run(child)
                            if created
                            else _marked_scheduler_unavailable(child)
                        )
                        if run_not_created:
                            return Response(
                                build_error_envelope(
                                    RUN_NOT_CREATED_DETAIL,
                                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                    code=RunSubmitOutcomeCode.RUN_NOT_CREATED.value,
                                ),
                                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                            )
                    # The rows are committed and the workflow may already be
                    # running: answer with the full created-run body, flagged so the
                    # client confirms it by idempotency key.
                    unconfirmed = {
                        "code": RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value,
                        "idempotency_key": idempotency_key,
                    }

        manifest = list(
            (child.payload.get("metadata") or {}).get("execution_manifest") or []
        )
        selected = list(
            (child.payload.get("metadata") or {}).get("selected_scenario_keys") or []
        )
        return Response(
            {
                "environment_id": str(environment.id),
                "job_id": str(child.id),
                "run_id": str(child.run_id),
                "run_test_id": str(child.run_test_id),
                "test_execution_id": str(child.test_execution_id),
                "scenario_count": len(selected),
                "trials": int((child.payload.get("metadata") or {}).get("trials") or 1),
                "total_calls": len(manifest) or int(child.scenario_count or 0),
                "state": child.state,
                "stage": child.current_stage,
                "max_credits": child.max_credits,
                # Readiness names the suite's cases, held-back ones included.
                "selection": (
                    None
                    if coder is not None
                    else (child.payload.get("metadata") or {}).get(
                        "readiness_selection"
                    )
                ),
                **created_run(environment, child, hidden=hidden),
                **unconfirmed,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def cancel(self, request, pk) -> Response:
        from simulate.services.hosted_harness import request_cancellation
        from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

        job = self._job(request, pk)
        if job is None:
            return Response(
                {"detail": "Hosted harness job not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        reason = request.validated_data["reason"]
        from simulate.services.harness_failure_attribution import viewer_audience

        audience = viewer_audience(request)
        was_waiting = job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
        canceled_job = request_cancellation(job, reason)
        if canceled_job.state in {
            HostedHarnessJob.State.CANCELED,
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
        }:
            # Parked copies and held builds end at once with no sandbox; waiting jobs
            # still need a best-effort workflow signal so their timer loop exits.
            if canceled_job.state == HostedHarnessJob.State.CANCELED and (
                was_waiting
                or canceled_job.cancel_confirmed_by
                == HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT
            ):
                try:
                    cancel_hosted_harness_gateway_workflow(str(job.id))
                except Exception:
                    logger.warning(
                        "hosted harness waiting workflow cancel signal failed job=%s",
                        job.id,
                        exc_info=True,
                    )
            job.refresh_from_db()
            return Response(serialize_job(job, audience=audience))
        try:
            cancel_hosted_harness_gateway_workflow(str(job.id))
        except Exception:
            logger.exception(
                "hosted harness workflow cancellation signal failed job=%s",
                job.id,
            )
            from simulate.services.live_view_flag import live_view_enabled
            from simulate.tasks.hosted_harness_cancel import (
                schedule_deferred_harness_cancel,
            )

            if not live_view_enabled(
                org=getattr(job, "organization_id", None)
            ) or not schedule_deferred_harness_cancel(str(job.id), reason=reason):
                try:
                    from simulate.services.hosted_harness_gateway import (
                        HostedHarnessGateway,
                    )

                    HostedHarnessGateway(require_provider=False).cancel(
                        job, reason=reason
                    )
                except Exception:
                    logger.exception(
                        "hosted harness direct cancellation fallback failed job=%s",
                        job.id,
                    )
                    return Response(
                        {
                            "detail": (
                                "Cancellation was recorded but cleanup could not be "
                                "confirmed; it will be retried."
                            )
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
        job.refresh_from_db()
        return Response(serialize_job(job, audience=audience))

    def adjust(self, request, pk) -> Response:
        from simulate.services.harness_build_questions import (
            enforce_build_free_text_gate,
        )
        from simulate.services.harness_failure_attribution import viewer_audience
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_gateway import HostedHarnessGateway

        job = self._job(request, pk)
        if job is None:
            return Response(
                build_error_envelope("Hosted harness job not found", status_code=404),
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            enforce_build_free_text_gate(job, is_adjust=True)
            job = HostedHarnessGateway().adjust(job, request.validated_data)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(serialize_job(job, audience=viewer_audience(request)))

    def send_message(self, request, pk) -> Response:
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_conversation import (
            enqueue_message,
            serialize_conversation,
        )
        from simulate.services.hosted_harness_ingress import _public_base_url
        from simulate.tasks.hosted_harness_conversation import (
            schedule_conversation_runtime,
        )

        job = self._job(request, pk)
        if job is None:
            return Response(
                {"detail": "Hosted harness job not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        terminal_states = {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }
        if job.state in terminal_states and (
            (job.payload or {}).get("metadata") or {}
        ).get("adaptation"):
            # Only the adaptation process answers its conversation, and it has exited.
            return Response(
                build_error_envelope(
                    "This adaptation has finished; start a new one to change it.",
                    status_code=status.HTTP_409_CONFLICT,
                    code="conversation_closed",
                ),
                status=status.HTTP_409_CONFLICT,
            )
        from simulate.services.harness_designs import is_design

        if job.state in terminal_states and is_design(
            (job.payload or {}).get("metadata") or {}
        ):
            # Only the design process answers its conversation, and it has exited.
            waiting = (job.failure or {}).get("code") in {
                "design_waiting",
                "design_unfinished",
            }
            return Response(
                build_error_envelope(
                    "This design stopped before it was finished; continue it to carry on."
                    if waiting
                    else "This design has finished; start a new design from it to change it.",
                    status_code=status.HTTP_409_CONFLICT,
                    code="conversation_closed",
                ),
                status=status.HTTP_409_CONFLICT,
            )
        if (
            job.state in terminal_states or job.state == HostedHarnessJob.State.PARKED
        ) and ((job.payload or {}).get("metadata") or {}).get("customization"):
            # Only the customization process answers its conversation, and it is paused
            # (waiting on Continue) or has exited.
            from simulate.services.harness_releases import continuable_customization

            continuable = continuable_customization(job)
            return Response(
                build_error_envelope(
                    "This customization stopped before it was finished; continue it to carry on."
                    if continuable
                    else "This customization has finished; start a new one to change it.",
                    status_code=status.HTTP_409_CONFLICT,
                    code="conversation_closed",
                ),
                status=status.HTTP_409_CONFLICT,
            )
        if job.state in terminal_states:
            conversation = (
                HostedHarnessConversation.no_workspace_objects.filter(job=job)
                .only("latest_workspace_object_key", "state")
                .first()
            )
            metadata = (job.payload or {}).get("metadata") or {}
            has_archive = bool(
                metadata.get("authoring_object_key")
                # A composition's workspace is assembled from its releases (contract §7.8).
                or metadata.get("release_composition")
                or getattr(conversation, "latest_workspace_object_key", None)
            )
            files_gone = (
                getattr(conversation, "state", None)
                == HostedHarnessConversation.State.RETIRED
            )
            if files_gone or (
                job.state == HostedHarnessJob.State.COMPLETED and not has_archive
            ):
                return Response(
                    {
                        "error": "conversation_workspace_not_ready",
                        "message": (
                            "This environment's saved files are no longer available; "
                            "rebuild it to chat."
                            if files_gone
                            else "This completed run has no saved authoring workspace to restore."
                        ),
                        "retryable": False,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            from simulate.services import harness_reviewed_builds

            if harness_reviewed_builds.has_chat_sources(job):
                from simulate.services.hosted_harness_conversation import (
                    ensure_conversation,
                    fail_source_mismatch,
                    load_workspace_archive,
                )
                from simulate.services.hosted_harness_gateway import chat_workspace_for

                try:
                    conversation = conversation or ensure_conversation(job)
                    body = chat_workspace_for(
                        job,
                        conversation,
                        chat_state=load_workspace_archive(conversation),
                    )
                    harness_reviewed_builds.chat_review(job, body)
                except HostedHarnessError as exc:
                    if (
                        exc.code == "conversation_source_snapshot_changed"
                        and conversation is not None
                    ):
                        fail_source_mismatch(conversation.id, exc.message)
                    return Response(exc.as_dict(), status=exc.status_code)
        data = request.validated_data
        from simulate.services.harness_build_questions import (
            enforce_build_free_text_gate,
        )

        try:
            enforce_build_free_text_gate(job, kind=data["kind"])
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        attachment = {}
        if review_id := data.get("source_review_id"):
            from simulate.models import HarnessSourceReview
            from simulate.services.harness_source_reviews import require_source_scope

            try:
                scope = require_source_scope(request, write=True)
            except HostedHarnessError as exc:
                return Response(exc.as_dict(), status=exc.status_code)
            if not HarnessSourceReview.objects.filter(
                **scope,
                id=review_id,
                owner=job,
                owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
            ).exists():
                return Response(
                    build_error_envelope("Source review not found.", status_code=404),
                    status=404,
                )
            attachment["source_review_id"] = str(review_id)

        # Checked before queueing, so a message never waits on a runtime that cannot call back.
        try:
            base_url = _public_base_url(request)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        replying_to_build = False
        if data.get("reply_to") is not None:
            existing_conv = (
                HostedHarnessConversation.no_workspace_objects.filter(job=job)
                .only("blocking_input")
                .first()
            )
            blocking = (existing_conv.blocking_input or {}) if existing_conv else {}
            if blocking.get("source") == "build" and str(
                blocking.get("message_id") or ""
            ) == str(data.get("reply_to")):
                replying_to_build = True
        try:
            if replying_to_build:
                conversation, _message, _created = enqueue_message(
                    job,
                    content=data["content"],
                    client_request_id=data["client_request_id"],
                    kind=data["kind"],
                    reply_to=data.get("reply_to"),
                    payload={
                        **{
                            key: value
                            for key, value in (data.get("payload") or {}).items()
                            if key not in {"from_platform", "source_review_id"}
                        },
                        **attachment,
                    },
                    server_payload={"_author_id": str(request.user.id)},
                    admit_authoring=False,
                    user=request.user,
                    base_url=base_url,
                )
            else:
                with transaction.atomic():
                    content = data["content"]
                    if is_design((job.payload or {}).get("metadata") or {}):
                        from simulate.services.harness_design_edits import (
                            fold_into_reply,
                        )

                        content = fold_into_reply(
                            job,
                            content=content,
                            reply_to=data.get("reply_to"),
                            client_request_id=data["client_request_id"],
                        )
                    conversation, _message, _created = enqueue_message(
                        job,
                        content=content,
                        client_request_id=data["client_request_id"],
                        kind=data["kind"],
                        reply_to=data.get("reply_to"),
                        payload={
                            **{
                                key: value
                                for key, value in (data.get("payload") or {}).items()
                                if key not in {"from_platform", "source_review_id"}
                            },
                            **attachment,
                        },
                        server_payload={"_author_id": str(request.user.id)},
                        admit_authoring=(
                            job.state in terminal_states
                            and data["kind"] == "user_message"
                        ),
                        user=request.user,
                        base_url=base_url,
                    )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except Exception as exc:
            response = _usage_limit_response(exc)
            if response is not None:
                return response
            raise
        if not replying_to_build:
            try:
                schedule_conversation_runtime(str(conversation.id), base_url)
            except Exception:
                return Response(
                    {
                        "error": "conversation_scheduler_unavailable",
                        "message": "The message was saved but its runtime could not be scheduled",
                        "retryable": True,
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        conversation.refresh_from_db()
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(
            serialize_conversation(conversation, audience=viewer_audience(request)),
            status=status.HTTP_202_ACCEPTED,
        )

    def rerun_saved(
        self,
        job_id: str,
        *,
        organization,
        workspace,
        environment_values: dict[str, str],
    ) -> dict[str, Any]:
        """Create a new Run from a saved environment without replacing history."""

        from uuid import uuid4

        from simulate.models import HostedHarnessSecret
        from simulate.services.hosted_harness import (
            HostedHarnessError,
            VersionPicks,
            create_selected_harness_run,
            requested_scenario_keys,
        )
        from simulate.services.hosted_harness_ingress import _public_base_url
        from simulate.temporal.client import start_hosted_harness_gateway_workflow

        base_url = _public_base_url(None, status_code=503)
        job = (
            HostedHarnessJob.no_workspace_objects.filter(
                id=job_id, organization=organization, workspace=workspace
            )
            .select_related("environment")
            .first()
        )
        if job is None:
            raise HostedHarnessError(
                "job_not_found",
                "saved hosted harness job was not found",
                status_code=404,
            )
        if job.state not in {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }:
            raise HostedHarnessError(
                "job_not_terminal",
                f"hosted harness job cannot be rerun while it is {job.state}",
                status_code=409,
            )
        environment = job.environment or job
        # Before a Run, a stored value or a new agent version exists.
        _refuse_paused_run(
            environment,
            environment_values,
            rerun_of=job if job.environment_id is not None else None,
        )

        prior_metadata = (job.payload or {}).get("metadata") or {}
        scenario_keys = requested_scenario_keys(prior_metadata)
        if not scenario_keys:
            scenario_keys = list(
                environment.scenario_registrations.order_by(
                    "created_at", "id"
                ).values_list("scenario_key", flat=True)
            )
            scenario_keys = _in_default_suite(environment, scenario_keys)
        trials = int(prior_metadata.get("trials") or 1)
        # Changed values of a versioned environment make a new agent version, checked
        # before the rerun runs it; otherwise they are stored as before.
        credentials_agent = (
            _rerun_credentials_agent(environment, job, environment_values)
            if environment_values
            else None
        )
        from simulate.services.credit_cap_migration import job_dollar_cap
        from simulate.services.harness_usage import is_cloud_billing_active

        # The child run stores its cap in $1.00 credits, so a parent still holding
        # $0.01 credits passes its cap on converted.
        parent_cap = job_dollar_cap(job)
        inherited_max_credits: Decimal | int | None = (
            parent_cap
            if job.environment_id is not None
            and parent_cap is not None
            and is_cloud_billing_active()
            else None
        )
        child, _ = create_selected_harness_run(
            environment,
            scenario_keys=scenario_keys,
            trials=trials,
            idempotency_key=str(uuid4()),
            rerun_of=job if job.environment_id is not None else None,
            split=job.split,
            picks=(
                VersionPicks(agent_version_id=credentials_agent.id)
                if credentials_agent is not None
                else None
            ),
            max_credits=inherited_max_credits,
            apply_policy=True,
            clamp_to_policy=True,
            # The same seed draws the same personas and variations again. The
            # environment's own seed is not a Run's: started from there, a new one is drawn.
            seed=job.seed if job.environment_id is not None else None,
        )

        if environment_values and credentials_agent is None:
            payload = copy.deepcopy(child.payload)
            secret_refs = dict((payload.get("agent") or {}).get("secret_refs") or {})
            for alias, secret_value in environment_values.items():
                key = f"harness-{alias.lower()}-{uuid4().hex}"
                HostedHarnessSecret.objects.create(
                    organization=organization,
                    name=key,
                    version="1",
                    encrypted_value=secret_value,
                )
                secret_refs[alias] = {
                    "manager": "platform-vault",
                    "key": key,
                    "version": "1",
                    "purpose": "target_provider",
                }
            payload.setdefault("agent", {})["secret_refs"] = secret_refs
            child.payload = payload
            child.save(update_fields=["payload", "updated_at"])

        retry_cfg = child.payload["retry"]
        try:
            start_hosted_harness_gateway_workflow(
                str(child.id),
                base_url,
                retry_cfg["max_infrastructure_attempts"],
                retry_cfg["initial_backoff_seconds"],
                retry_cfg["max_backoff_seconds"],
            )
        except Exception:
            HostedHarnessJob.no_workspace_objects.filter(id=child.id).update(
                state=HostedHarnessJob.State.FAILED,
                current_stage="failed",
                terminal_at=timezone.now(),
                failure={
                    "domain": "infrastructure",
                    "stage": "queued",
                    "code": "scheduler_unavailable",
                    "message": "Hosted rerun could not be scheduled",
                },
            )
            if child.test_execution_id is not None:
                TestExecution.no_workspace_objects.filter(
                    id=child.test_execution_id
                ).update(
                    status=TestExecution.ExecutionStatus.FAILED,
                    completed_at=timezone.now(),
                    error_reason="Hosted rerun could not be scheduled",
                )
            raise
        child.refresh_from_db()
        return serialize_job(child, audience="customer")

    # Editable fields; behavioural and re-proof ones are refused when the caller declines a re-proof.
    _DESCRIPTIVE_FIELDS = frozenset({"tests", "sources", "must_pass"})
    # `faults` are the scenario's test conditions: what the world does to the agent's calls, so a re-proof.
    _BEHAVIOURAL_FIELDS = frozenset(
        {"max_turns", "background_noise", "keywords", "faults"}
    )
    # What the checks are proved against: an edit leaves the case Draft until it is validated again.
    _REPROOF_FIELDS = frozenset({"negative_controls"})
    _PERSONA_FIELDS = frozenset(
        {
            "personality",
            "communication_style",
            "accent",
            "languages",
            "occupation",
            "location",
        }
    )

    @classmethod
    def _behavioural_fields(cls) -> frozenset[str]:
        """The behavioural fields an amend takes: `faults` only while actors are on."""
        from simulate.services.harness_versioning.versions import actors_enabled

        if actors_enabled():
            return cls._BEHAVIOURAL_FIELDS
        return cls._BEHAVIOURAL_FIELDS - {"faults"}

    def _editing_contract(self, spoken: bool = True) -> dict[str, Any]:
        """Which fields an amend will take, and which of them cannot be taken without a re-proof."""
        from simulate.models.agent_definition import AgentDefinition
        from simulate.models.persona import Persona
        from simulate.services.harness_scenarios import NOISE_LABELS

        # A call has no turn budget; a chat has no accent or room behind the caller.
        behavioural = self._behavioural_fields() - (
            {"max_turns"} if spoken else {"background_noise"}
        )
        persona = self._PERSONA_FIELDS - (set() if spoken else {"accent"})
        vocabulary = {
            "personality": Persona.PersonalityChoices,
            "communication_style": Persona.CommunicationStyleChoices,
            "accent": Persona.AccentChoices,
            "languages": AgentDefinition.LanguageChoices,
            "occupation": Persona.ProfessionChoices,
            "location": Persona.LocationChoices,
        }
        return {
            "editable_fields": sorted(
                self._DESCRIPTIVE_FIELDS | behavioural | self._REPROOF_FIELDS
            ),
            "persona_fields": sorted(persona),
            "persona_choices": {
                field: (
                    list(vocabulary[field].labels)
                    if field == "languages"
                    else [value for value, _ in vocabulary[field].choices]
                )
                for field in sorted(persona)
            },
            "noise_choices": (
                [bed for bed in NOISE_LABELS if bed != "present"] if spoken else []
            ),
            "rework_fields": sorted(behavioural | persona | self._REPROOF_FIELDS),
        }

    def list_scenarios(self, request, pk) -> Response:
        """One page of a run's authored scenarios, in the order they were written."""
        from tfc.utils.pagination import ExtendedPageNumberPagination

        job = _per_case_readable(_scoped_job(request, pk))
        if job is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        from simulate.services.harness_scenarios import (
            apply_filters,
            apply_ordering,
            apply_search,
            field_catalogue,
            group_counts,
            grouped,
            index_scenarios,
            scenario_labels,
            scenario_row,
        )
        from simulate.services.harness_versioning.drafts import draft_rows

        # The unsaved scenarios when the environment has them, numbered as Save will.
        drafted = draft_rows(job)
        unfiltered_drafted = drafted
        queryset: Any = HostedHarnessScenario.no_workspace_objects.filter(
            job=job
        ).select_related("scenario", "call_execution")
        if drafted is not None:
            queryset = drafted
        elif not queryset.filter(number__isnull=False).exists():
            # Runs from before indexing: index from the stage output or the unpacked archive.
            artefact = (
                HostedHarnessStageOutput.no_workspace_objects.filter(
                    job=job, kind="scenarios"
                )
                .values_list("data", flat=True)
                .first()
            )
            if not artefact:
                artefact = next(
                    (
                        one.get("data")
                        for one in (job.stage_outputs or [])
                        if isinstance(one, dict) and one.get("kind") == "scenarios"
                    ),
                    None,
                )
            if isinstance(artefact, list) and artefact:
                index_scenarios(job, artefact)
                queryset = HostedHarnessScenario.no_workspace_objects.filter(
                    job=job
                ).select_related("scenario", "call_execution")
        validated_query = getattr(request, "validated_query_data", None) or {}
        lifecycle = _lifecycle_for_list(job, request.query_params)
        if isinstance(lifecycle, Response):
            return lifecycle
        queryset, drafted = _narrow_by_lifecycle(
            job,
            queryset,
            drafted,
            lifecycle,
            request.query_params,
            must_pass_filter=validated_query.get("must_pass"),
        )
        # Filter choices are counted before filtering, or picking one value would hide the others.
        search_term = (
            validated_query.get("search")
            if "search" in validated_query
            else request.query_params.get("search", "")
        )
        queryset = apply_search(queryset, search_term or "")
        offerable = queryset
        queryset = apply_filters(queryset, request.query_params)
        from simulate.services.harness_scenario_tags import (
            filter_by_tags,
            tag_field,
            tags_by_key,
        )

        queryset = filter_by_tags(job, queryset, request.query_params)
        if job.environment_id is None:
            from simulate.selectors.harness_named_suites import filter_by_named_suite
            from simulate.selectors.harness_quality_review import (
                filter_by_quality_review,
            )

            named_suite_filter = (
                validated_query.get("named_suite_id")
                if "named_suite_id" in validated_query
                else request.query_params.get("named_suite_id")
            )
            quality_review_filter = (
                validated_query.get("quality_review")
                if "quality_review" in validated_query
                else request.query_params.getlist("quality_review")
            )
            queryset = filter_by_named_suite(
                environment=job,
                rows=queryset,
                suite_id=named_suite_filter,
            )
            queryset = filter_by_quality_review(
                environment=job,
                rows=queryset,
                statuses=quality_review_filter or (),
            )
        from simulate.services.harness_scenarios import DEFAULT_GROUP_BY, ScenarioRows

        asked = (
            validated_query.get("group_by")
            if "group_by" in validated_query
            else request.query_params.get("group_by")
        )
        group_by = DEFAULT_GROUP_BY if asked is None else asked
        ordering_value = (
            validated_query.get("ordering")
            if "ordering" in validated_query
            else request.query_params.get("ordering", "")
        )
        if (
            group_by == "batch"
            and not ordering_value
            and not isinstance(queryset, ScenarioRows)
        ):
            queryset = queryset.order_by(
                F("batch__created_at").desc(nulls_last=True),
                "batch_id",
                "number",
            )
        else:
            queryset = apply_ordering(queryset, ordering_value or "")

        paginator = ExtendedPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request)
        from simulate.services.harness_actor_rules import (
            actor_rules,
            private_scenario_fields,
        )
        from simulate.services.harness_environment import (
            environment_actor_side,
            normalize_scenario_persona,
            registration_key,
            scenario_stage_docs_by_key,
            working_contract,
        )
        from simulate.services.harness_tool_reach import door_reach, fault_targets

        page = list(page or [])
        # The environment's files are read only for a page that has actors to resolve or faults to name.
        actor_cast, rules = (
            environment_actor_side(job)
            if any(one.actors or one.faults for one in page)
            else ([], actor_rules({}))
        )
        contract = working_contract(job)[0]
        targets = fault_targets(contract, rules, actor_cast)
        door = targets if door_reach(contract) else None
        labels = scenario_labels(job)

        from simulate.models.harness_quality_review import QualityReviewStatus
        from simulate.selectors.evidence_import import (
            scenario_provenance as evidence_scenario_provenance,
        )
        from simulate.selectors.harness_named_suites import (
            latest_scenario_digests,
            page_named_suite_members,
            serialize_named_suites_by_scenario,
        )
        from simulate.selectors.harness_quality_review import (
            page_quality_reviews,
            quality_review_counts,
            serialize_quality_reviews_by_scenario,
        )
        from simulate.selectors.harness_scenario_batches import (
            batch_groups_by_scenario,
        )
        from simulate.selectors.harness_scenario_provenance import (
            scenario_provenance_by_key,
        )
        from simulate.selectors.harness_scenario_runs import recent_runs_by_scenario
        from simulate.services.harness_scenarios import PROVENANCE_GROUP_BY
        from simulate.services.harness_source_citations import visible_citations

        page_keys = [one.scenario_key for one in page]
        tagged = tags_by_key(job, page_keys)
        citations = visible_citations(request, job, page)
        stage_docs = scenario_stage_docs_by_key(job)
        origins = evidence_scenario_provenance(job, page_keys)
        is_environment = job.environment_id is None
        all_filtered_keys = (
            list(queryset.values_list("scenario_key", flat=True))
            if is_environment
            else []
        )
        current_suite_id = (
            lifecycle["suite"].id
            if lifecycle is not None and lifecycle.get("suite") is not None
            else job.suite_version_id
        )
        recent_runs = (
            recent_runs_by_scenario(
                job, page_keys, current_suite_version_id=current_suite_id
            )
            if is_environment and page_keys
            else {}
        )
        page_suite_members = (
            page_named_suite_members(environment=job, scenario_keys=page_keys)
            if is_environment and page_keys
            else []
        )
        page_reviews = (
            page_quality_reviews(environment=job, scenario_keys=page_keys)
            if is_environment and page_keys
            else []
        )
        digest_keys = [
            *(member.scenario_key for member in page_suite_members),
            *(
                review.scenario_key
                for review in page_reviews
                if review.status != QualityReviewStatus.UNREVIEWED
            ),
        ]
        shared_digests = (
            latest_scenario_digests(environment=job, scenario_keys=digest_keys)
            if is_environment and digest_keys
            else {}
        )
        named_suites = (
            serialize_named_suites_by_scenario(
                members=page_suite_members,
                current_digests=shared_digests,
            )
            if page_suite_members
            else {}
        )
        quality_reviews = (
            serialize_quality_reviews_by_scenario(
                reviews=page_reviews,
                current_digests=shared_digests,
            )
            if page_reviews
            else {}
        )
        provenance_scope_keys = (
            all_filtered_keys if group_by in PROVENANCE_GROUP_BY else page_keys
        )
        provenance = (
            scenario_provenance_by_key(job, provenance_scope_keys)
            if is_environment
            else {}
        )

        def row_of(one: HostedHarnessScenario) -> dict[str, Any]:
            row = scenario_row(
                one,
                targets=door,
                fault_targets=targets,
                actor_cast=actor_cast,
                label=labels.get(one.scenario_key),
            )
            doc = stage_docs.get(registration_key(one.scenario_key)) or {}
            surface_task = doc.get("surface_task")
            persona_fallback = (
                normalize_scenario_persona(doc.get("persona"))
                if not row.get("persona")
                else None
            )
            scenario_provenance = provenance.get(one.scenario_key) or {
                "batch": None,
                "provenance_source": None,
                "added_by": None,
                "added_at": None,
            }
            row = {
                **row,
                **({"persona": persona_fallback} if persona_fallback else {}),
                **(
                    {"surface_task": surface_task}
                    if isinstance(surface_task, dict) and surface_task
                    else {}
                ),
                "tags": tagged.get(one.scenario_key, []),
                "source_citations": citations.get(one.scenario_key, []),
                "evidence_origin": origins.get(one.scenario_key),
                "recent_runs": recent_runs.get(one.scenario_key, []),
                "provenance_source": scenario_provenance["provenance_source"],
                "added_by": scenario_provenance["added_by"],
                "added_at": scenario_provenance["added_at"],
                "batch": scenario_provenance["batch"],
                "named_suites": named_suites.get(one.scenario_key, []),
                "quality_review": quality_reviews.get(one.scenario_key),
            }
            draft_behavioural = getattr(one, "draft_behavioural_change", True)
            return _with_lifecycle(
                row if drafted is None else {**row, "draft_change": one.draft_change},
                lifecycle,
                draft_sources=(
                    getattr(one, "draft_sources", None)
                    if draft_behavioural or getattr(one, "draft_sources_changed", False)
                    else None
                ),
                draft_must_pass=getattr(one, "draft_must_pass", None),
                draft_negative_controls=getattr(one, "draft_negative_controls", None),
                draft_behavioural_change=draft_behavioural,
            )

        rows = grouped([row_of(one) for one in page], group_by)
        response = paginator.get_paginated_response(rows)
        if drafted is not None:
            response.data["draft"] = drafted.draft
        response.data["groups"] = group_counts(
            rows,
            queryset,
            group_by,
            labels,
            tags_by_key(job, all_filtered_keys)
            if is_environment and group_by == "tag"
            else (
                tags_by_key(job, queryset.values_list("scenario_key", flat=True))
                if group_by == "tag"
                else None
            ),
            provenance=provenance if group_by in PROVENANCE_GROUP_BY else None,
            batch_groups=(
                batch_groups_by_scenario(
                    environment=job,
                    scenario_keys=all_filtered_keys,
                )
                if is_environment and group_by == "batch"
                else None
            ),
            suites=(
                _suite_names_by_key(job, all_filtered_keys)
                if is_environment and group_by == "suite"
                else None
            ),
        )
        if is_environment:
            if lifecycle is not None:
                quality_review_scope_keys = list(
                    _effective_lifecycle_views(lifecycle, unfiltered_drafted).keys()
                )
            else:
                quality_review_scope_keys = list(
                    HostedHarnessScenario.no_workspace_objects.filter(
                        job=job, archived_at__isnull=True
                    ).values_list("scenario_key", flat=True)
                )
            response.data["quality_review_counts"] = quality_review_counts(
                environment=job,
                scenario_keys=quality_review_scope_keys,
            )
        response.data["group_by"] = group_by
        from simulate.services.harness_environment import AGENT_TYPE_VOICE, agent_type

        spoken = agent_type(job) == AGENT_TYPE_VOICE
        from simulate.services.harness_environment import call_actor_labels

        response.data["fields"] = field_catalogue(
            offerable, spoken=spoken, call_actor_labels=lambda: call_actor_labels(job)
        )
        tags_entry = tag_field(job, offerable)
        if tags_entry is not None:
            response.data["fields"].append(tags_entry)
        response.data["scenario_editing"] = self._editing_contract(spoken)
        # The scenario fields only the grader reads, as the environment's sealed rules name them: never shown to
        # the agent or to a simulated person.
        response.data["private_fields"] = private_scenario_fields(rules)
        from simulate.services.harness_scenarios import GROUPINGS

        environment_only_groupings = {"batch", "source", "added_by"}
        response.data["groupings"] = [
            dict(one)
            for one in GROUPINGS
            if (spoken or one["value"] != "accent")
            and (is_environment or one["value"] not in environment_only_groupings)
        ]
        from simulate.services.harness_scenarios import level_labels_for

        response.data["level_labels"] = level_labels_for(rows, response.data["fields"])
        if lifecycle is not None:
            from simulate.services.harness_scenario_lifecycle import (
                dropped_cases,
                lifecycle_counts,
                must_pass_summary,
            )

            response.data["lifecycle_counts"] = lifecycle_counts(
                list(lifecycle["views"].values()) + lifecycle["archived"]
            )
            if is_environment:
                effective_views = _effective_lifecycle_views(
                    lifecycle, unfiltered_drafted
                )
                must_pass_keys = [
                    key
                    for key, view in effective_views.items()
                    if view.get("must_pass")
                ]
                missing_must_pass_keys = [
                    key for key in must_pass_keys if key not in recent_runs
                ]
                latest_must_pass_runs = dict(recent_runs)
                if missing_must_pass_keys:
                    latest_must_pass_runs.update(
                        recent_runs_by_scenario(
                            job,
                            missing_must_pass_keys,
                            current_suite_version_id=current_suite_id,
                            limit_per_scenario=1,
                        )
                    )
                response.data["must_pass_summary"] = must_pass_summary(
                    effective_views, latest_must_pass_runs
                )
            dropped, restored = dropped_cases(lifecycle["suite"], lifecycle["views"])
            response.data["dropped"] = dropped
            response.data["restored"] = restored
        return response

    def scenario_coverage(self, request, pk) -> Response:
        """The suite's coverage grid, over the filtered suite rather than a page."""
        job = _per_case_readable(_scoped_job(request, pk))
        if job is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        from simulate.services.harness_scenarios import (
            DEFAULT_COL_AXIS,
            DEFAULT_ROW_AXIS,
            apply_filters,
            apply_search,
            coverage_grid,
        )
        from simulate.services.harness_versioning.drafts import draft_rows

        queryset = draft_rows(job)
        if queryset is None:
            queryset = HostedHarnessScenario.no_workspace_objects.filter(job=job)
        queryset = apply_search(queryset, request.query_params.get("search", ""))
        queryset = apply_filters(queryset, request.query_params)
        from simulate.services.harness_scenario_tags import filter_by_tags

        queryset = filter_by_tags(job, queryset, request.query_params)
        from simulate.services.harness_environment import AGENT_TYPE_VOICE, agent_type

        grid = coverage_grid(
            queryset,
            request.query_params.get("row_axis") or DEFAULT_ROW_AXIS,
            request.query_params.get("col_axis") or DEFAULT_COL_AXIS,
            spoken=agent_type(job) == AGENT_TYPE_VOICE,
        )
        from simulate.services.harness_scenario_lifecycle import workflow_proofs
        from simulate.services.harness_scenario_sources import requested_uncovered

        return Response(
            {
                **grid,
                **uncovered_levels(job),
                "workflows": workflow_proofs(job),
                "requested_uncovered": requested_uncovered(job),
            }
        )

    def amend_scenarios(self, request, pk) -> Response:
        """Edit an environment's authored suite, one receipt per requested change. Every receipt lists the test
        conditions it refused (`problems`), empty unless it refused faults."""
        response = self._amend_scenarios(request, pk)
        receipts = (
            response.data.get("receipts") if isinstance(response.data, dict) else None
        )
        for receipt in receipts or []:
            receipt.setdefault("problems", [])
        return response

    def _amend_scenarios(self, request, pk) -> Response:
        from simulate.services.harness_releases import composition_of
        from simulate.services.hosted_harness_gateway import (
            SCENARIO_EDIT_ON_RUN,
            AuthoringArchiveKept,
            push_scenarios_into_live_sandbox,
            rewrite_authoring_scenarios,
            rewrite_conversation_scenarios,
        )

        changes = request.validated_data["changes"]
        rework = bool(request.validated_data.get("rework", True))
        with transaction.atomic():
            # Scope before locking, so a busy lock never reveals a job outside the caller's scope.
            scoped = _scoped_job(request, pk)
            if scoped is None:
                return Response(
                    {"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND
                )
            if scoped.environment_id is not None:
                # A run's suite is a copy taken when it started; scenarios are edited on
                # the environment, which holds the current suite.
                return Response(
                    {
                        "error": SCENARIO_EDIT_ON_RUN,
                        "message": "Edit scenarios from the environment",
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            job = (
                HostedHarnessJob.no_workspace_objects.select_for_update()
                .filter(id=scoped.id)
                .first()
            )
            if job is None:
                return Response(
                    {"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND
                )
            if composition_of(job) is not None:
                # Its suite is a sealed release: a change is a proved child suite (§7.8).
                return Response(
                    build_error_envelope(
                        "A prebuilt environment's scenarios change through its chat, "
                        "where each change is proved and saved as a new suite version.",
                        status_code=status.HTTP_409_CONFLICT,
                        code="composition_edit_in_chat",
                    ),
                    status=status.HTTP_409_CONFLICT,
                )
            output = (
                HostedHarnessStageOutput.no_workspace_objects.select_for_update()
                .filter(job=job, kind="scenarios")
                .first()
            )
            suite = list(output.data or []) if output is not None else None
            if suite is None:
                suite = [
                    dict(one)
                    for one in next(
                        (
                            item.get("data") or []
                            for item in (job.stage_outputs or [])
                            if item.get("kind") == "scenarios"
                        ),
                        [],
                    )
                ]
            from simulate.services.harness_versioning import drafts
            from simulate.services.hosted_harness import HostedHarnessError
            from simulate.services.hosted_harness_gateway import _scenario_token

            # Where drafts apply, an edit goes to the unsaved changes, on top of them.
            on_draft = drafts.drafts_apply(job)
            draft_numbering = None
            suite_draft = None
            if on_draft:
                try:
                    drafts.require_no_rebuild(job, piece="suite")
                except HostedHarnessError as exc:
                    return Response(exc.as_dict(), status=exc.status_code)
                suite_draft = drafts.fresh_draft(job, "suite")
                if suite_draft is not None:
                    documents = suite_draft.documents or {}
                    suite = [dict(one) for one in documents.get("scenarios") or []]
                    by_token = {
                        _scenario_token(one.get("scenario_key") or one.get("name")): one
                        for one in suite
                    }
                    draft_numbering = {
                        pair["number"]: str(
                            (by_token.get(_scenario_token(pair["doc_key"])) or {}).get(
                                "name"
                            )
                            or pair["key"]
                        )
                        for pair in documents.get("pairs") or []
                    }
            if not suite:
                return Response(
                    {
                        "error": "no_authored_suite",
                        "message": "this run has no authored scenarios to amend",
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            by_name = {str(one.get("name") or ""): one for one in suite}
            receipts: list[AmendReceipt] = []
            touched = False
            changed: set[str] = set()
            # Fields set earlier in this batch: an equal value repeats that edit.
            fields_set: set[tuple[str, str]] = set()
            # One change may name many scenarios; each gets its own receipt.
            spread: list[dict[str, Any]] = []
            for change in changes:
                said = change.get("scenarios") or change.get("scenario")
                # Resolve numbers against stored numbering, not list position.
                numbering = draft_numbering or {
                    row.number: row.name or row.scenario_key
                    for row in HostedHarnessScenario.no_workspace_objects.filter(
                        job=job, number__isnull=False
                    )
                }
                meant = scenarios_meant(said, suite, numbering or None)
                if not meant:
                    receipts.append(
                        {
                            "scenario": str(change.get("scenario") or ""),
                            "outcome": "refused",
                            "why": "nothing in this suite answers to that",
                            "code": "scenario_unknown",
                            "field": None,
                        }
                    )
                    continue
                spread.extend({**change, "scenario": name} for name in meant)
            # Read once, and only when a change sets a scenario's faults.
            fault_targets: list[FaultTarget] | None = None
            cast: list[ActorRecord] = []
            targets_read = False
            for change in spread:
                name = str(change.get("scenario") or "")
                target = by_name.get(name)
                if target is None:
                    receipts.append(
                        {
                            "scenario": name,
                            "outcome": "refused",
                            "why": "no scenario of that name in this suite",
                            "code": "scenario_unknown",
                            "field": None,
                        }
                    )
                    continue
                op = str(change.get("op") or "")
                if op == "drop":
                    if not rework:
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "refused",
                                "why": "dropping a scenario changes the suite, so it needs a re-proof",
                                "code": "needs_rework",
                                "field": None,
                            }
                        )
                        continue
                    suite = [one for one in suite if one is not target]
                    by_name.pop(name, None)
                    touched = True
                    receipts.append(
                        {
                            "scenario": name,
                            "outcome": "applied",
                            "why": "dropped",
                            "code": "applied",
                            "field": None,
                        }
                    )
                    continue
                if op == "set_field":
                    field = str(change.get("field") or "")
                    if field in self._DESCRIPTIVE_FIELDS:
                        pass
                    elif field in self._REPROOF_FIELDS:
                        if not rework:
                            receipts.append(
                                {
                                    "scenario": name,
                                    "outcome": "refused",
                                    "why": f"{field} are what the checks are proved against, so they need a re-proof",
                                    "code": "needs_rework",
                                    "field": field,
                                }
                            )
                            continue
                    elif field in self._behavioural_fields():
                        if not rework:
                            receipts.append(
                                {
                                    "scenario": name,
                                    "outcome": "refused",
                                    "why": f"{field} changes what the run does, so it needs a re-proof",
                                    "code": "needs_rework",
                                    "field": field,
                                }
                            )
                            continue
                    else:
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "refused",
                                "why": f"{field} is not editable: it is proved, not described",
                                "code": "not_editable",
                                "field": field,
                            }
                        )
                        continue
                    value_problem = _scenario_value_problem(field, change.get("value"))
                    if value_problem:
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "refused",
                                "why": value_problem,
                                "code": "edit_invalid",
                                "field": field,
                            }
                        )
                        continue
                    if field == "sources":
                        from simulate.services.harness_scenario_sources import (
                            source_problems,
                        )

                        sources = change.get("value")
                        problems = source_problems(sources, require_one=True)
                        # No problems means a non-empty list; the check narrows it.
                        if problems or not isinstance(sources, list):
                            receipts.append(
                                {
                                    "scenario": name,
                                    "outcome": "refused",
                                    "why": problems[0],
                                    "code": "edit_invalid",
                                    "field": field,
                                }
                            )
                            continue
                    if field == "must_pass" and not isinstance(
                        change.get("value"), bool
                    ):
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "refused",
                                "why": "must_pass must be true or false",
                                "code": "edit_invalid",
                                "field": field,
                            }
                        )
                        continue
                    if field == "negative_controls":
                        from simulate.services.harness_scenario_sources import (
                            negative_control_problems,
                        )

                        problems = negative_control_problems(
                            change.get("value"), target.get("sub_goals") or []
                        )
                        if problems:
                            receipts.append(
                                {
                                    "scenario": name,
                                    "outcome": "refused",
                                    "why": problems[0],
                                    "code": "edit_invalid",
                                    "field": field,
                                }
                            )
                            continue
                    if field == "faults":
                        from simulate.services.harness_environment import (
                            edit_fault_side,
                        )
                        from simulate.services.scenario_faults import (
                            faults_as_stored,
                            faults_problems,
                            scenario_approvers,
                        )

                        change = {
                            **change,
                            "value": faults_as_stored(change.get("value")),
                        }
                        if not targets_read:
                            (fault_targets, cast), targets_read = (
                                edit_fault_side(job),
                                True,
                            )
                        fault_problems = faults_problems(
                            change.get("value"),
                            fault_targets,
                            approvers=scenario_approvers(target, cast),
                        )
                        if fault_problems:
                            said = "; ".join(one["message"] for one in fault_problems)
                            receipts.append(
                                {
                                    "scenario": name,
                                    "outcome": "refused",
                                    "why": f"the test world cannot apply this test condition: {said}",
                                    "code": "fault_invalid",
                                    "field": "faults",
                                    # Each under its own fault: its place in the list, its field and why.
                                    "problems": fault_problems,
                                }
                            )
                            continue
                    if (
                        not on_draft
                        and (name, field) not in fields_set
                        and _same_field_value(target, field, change.get("value"))
                    ):
                        # Nothing to save: the archive, and the Runs keyed to it, stay.
                        # Drafts never rewrite the archive; _amend_draft answers there.
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "applied",
                                "why": f"{field} unchanged: it already has that value",
                                "code": "unchanged",
                                "field": field,
                            }
                        )
                        continue
                    if field == "sources":
                        _store_edited_sources(job, target, change.get("value"))
                    target[field] = change.get("value")
                    fields_set.add((name, field))
                    touched = True
                    changed.add(name)
                    receipts.append(
                        {
                            "scenario": name,
                            "outcome": "applied",
                            "why": f"{field} updated",
                            "code": "applied",
                            "field": field,
                        }
                    )
                    continue
                if op == "set_persona":
                    if not rework:
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "refused",
                                "why": "the persona is what the agent hears, so it needs a re-proof",
                                "code": "needs_rework",
                                "field": "persona",
                            }
                        )
                        continue
                    given = dict(change.get("persona") or {})
                    unknown = sorted(set(given) - self._PERSONA_FIELDS)
                    if unknown:
                        receipts.append(
                            {
                                "scenario": name,
                                "outcome": "refused",
                                "why": f"not editable on a persona: {', '.join(unknown)}",
                                "code": "not_editable",
                                "field": "persona",
                            }
                        )
                        continue
                    persona = dict(target.get("persona") or {})
                    persona.update(
                        {
                            key: value
                            for key, value in given.items()
                            if value is not None
                        }
                    )
                    target["persona"] = persona
                    touched = True
                    changed.add(name)
                    receipts.append(
                        {
                            "scenario": name,
                            "outcome": "applied",
                            "why": "persona updated",
                            "code": "applied",
                            "field": "persona",
                        }
                    )
                    continue
                receipts.append(
                    {
                        "scenario": name,
                        "outcome": "refused",
                        "why": f"unknown change {op!r}",
                        "code": "unknown_change",
                        "field": None,
                    }
                )
            # Only the scenarios this amend changed pass the gates again.
            if changed:
                try:
                    from fi.alk.harness.scenario import Scenario, scenario_edit_problems
                except (
                    ImportError
                ):  # the harness package ships in the runner image, not the web backend
                    scenario_edit_problems = None

                rejected = []
                for one in (
                    [one for one in suite if str(one.get("name") or "") in changed]
                    if scenario_edit_problems
                    else ()
                ):
                    try:
                        edit_problems = scenario_edit_problems(
                            Scenario.model_validate(one)
                        )
                    except Exception:  # noqa: BLE001 - a document we cannot read is the edit's fault
                        edit_problems = ["the edited scenario could not be read"]
                    if edit_problems:
                        rejected.append((str(one.get("name") or ""), edit_problems))
                if rejected:
                    named = {name for name, _ in rejected}
                    return Response(
                        {
                            "receipts": [
                                {
                                    "scenario": name,
                                    "outcome": "refused",
                                    "why": "; ".join(problems),
                                    "code": "edit_invalid",
                                    "field": None,
                                }
                                for name, problems in rejected
                            ]
                            + [
                                one
                                for one in receipts
                                if one.get("scenario") not in named
                                and one.get("outcome") == "refused"
                            ]
                        }
                    )
            if touched and on_draft:
                return self._amend_draft(
                    job,
                    suite,
                    receipts,
                    request.user,
                    had_draft=suite_draft is not None,
                )
            if touched:
                # The archive a run replays changes first; if it cannot, nothing changes.
                try:
                    rewrite_authoring_scenarios(job, suite, user=request.user)
                    rewrite_conversation_scenarios(job, suite)
                except AuthoringArchiveKept as kept:
                    if kept.code in {
                        "version_conflict",
                        "scenario_key_retired",
                        "scenario_key_taken",
                        SCENARIO_EDIT_ON_RUN,
                    }:
                        return Response(
                            {"error": kept.code, "message": str(kept)},
                            status=kept.status_code or status.HTTP_409_CONFLICT,
                        )
                    return Response(
                        {
                            "receipts": [
                                {
                                    **one,
                                    "outcome": "refused",
                                    "why": f"nothing changed: {kept}",
                                    "code": "not_saved",
                                }
                                if one.get("code") == "applied"
                                else one
                                for one in receipts
                            ]
                        }
                    )
                if output is not None:
                    output.data = suite
                    output.summary = f"{len(suite)} pre-authored scenarios"
                    output.save(update_fields=["data", "summary", "updated_at"])
                else:
                    job.stage_outputs = [
                        {**item, "data": suite}
                        if item.get("kind") == "scenarios"
                        else item
                        for item in (job.stage_outputs or [])
                    ]
                    job.save(update_fields=["stage_outputs", "updated_at"])
                # Write to the archive, the live guest and the index, or the edit reverts or hides.
                try:
                    from simulate.services.harness_scenarios import index_scenarios

                    index_scenarios(job, suite, prune=True)
                except Exception:  # noqa: BLE001 - the edit itself applied; the index can lag
                    logger.warning(
                        "harness_scenario_reindex_failed job_id=%s",
                        job.id,
                        exc_info=True,
                    )
                delivered = push_scenarios_into_live_sandbox(job, suite)
                if delivered:
                    receipts = [
                        AmendReceipt(**{**one, "outcome": "queued"})
                        if one.get("code") == "applied"
                        else one
                        for one in receipts
                    ]
        return Response({"receipts": receipts})

    def _amend_draft(self, job, suite, receipts, user, *, had_draft: bool) -> Response:
        """Write an amended suite into the unsaved changes; nothing runs it until Save. An edit that leaves no draft
        where there was none changed nothing: the saved version already reads that way."""
        from simulate.services.harness_versioning import drafts
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_gateway import AuthoringArchiveKept

        def kept(why: str, code: str = "not_saved") -> Response:
            return Response(
                {
                    "receipts": [
                        (
                            {
                                **one,
                                "outcome": "refused",
                                "why": f"nothing changed: {why}",
                                "code": code,
                            }
                            if one.get("outcome") == "applied"
                            else one
                        )
                        for one in receipts
                    ]
                }
            )

        try:
            write = drafts.write_suite_edit(job, suite, user=user)
        except HostedHarnessError as exc:
            if exc.code in {"scenario_key_retired", "scenario_key_taken"}:
                return Response(
                    {"error": exc.code, "message": exc.message},
                    status=exc.status_code,
                )
            return kept(
                exc.message, exc.code if exc.code == "fault_invalid" else "not_saved"
            )
        except AuthoringArchiveKept as refused:
            return kept(str(refused))
        if write is None:
            return kept("the change could not be saved")
        draft = write.suite
        if draft is None and not had_draft:
            return kept("the saved version already has this")
        return Response(
            {
                "receipts": receipts,
                "draft": (
                    {"id": str(draft.id), "revision": draft.revision}
                    if draft is not None
                    else None
                ),
            }
        )

    def _extend_in_chat(
        self, request, job, count, guidance, client_request_id
    ) -> Response:
        """Extend through the builder: where drafts apply its scenarios land in the
        unsaved changes; a composition's builder saves them as its chat does."""
        from uuid import uuid4

        from simulate.services.harness_environment import scenario_count
        from simulate.services.harness_versioning import drafts
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_conversation import (
            CHAT_CHECKPOINT_MAX_SCENARIOS,
            enqueue_message,
        )
        from simulate.services.hosted_harness_ingress import _public_base_url
        from simulate.tasks.hosted_harness_conversation import (
            schedule_conversation_runtime,
        )

        if job.state != HostedHarnessJob.State.COMPLETED:
            # Only a finished environment takes the builder's save.
            raise HostedHarnessError(
                "environment_busy",
                "The environment isn't ready; scenarios can't be added now",
                status_code=409,
            )
        if HostedHarnessConversation.no_workspace_objects.filter(
            job=job, state=HostedHarnessConversation.State.RETIRED
        ).exists():
            raise HostedHarnessError(
                "conversation_workspace_not_ready",
                "This environment's saved files are no longer available; rebuild it "
                "to chat.",
                status_code=409,
            )
        drafts.require_no_rebuild(job, piece="suite")
        suite_draft = drafts.fresh_draft(job, "suite")
        if suite_draft is not None:
            held = suite_draft.scenario_count
        else:
            # A suite an edit has emptied holds none, whatever count it was built with.
            live = HostedHarnessScenario.no_workspace_objects.filter(job=job).count()
            held = scenario_count(job, registered=live)
        # The builder's save has to hold them all, so a larger total would be refused later.
        if held + count > CHAT_CHECKPOINT_MAX_SCENARIOS:
            raise HostedHarnessError(
                "scenario_limit_exceeded",
                f"a hosted run can contain at most {CHAT_CHECKPOINT_MAX_SCENARIOS} "
                "scenarios",
                status_code=422,
            )
        base_url = _public_base_url(request)
        conversation, _message, _created = enqueue_message(
            job,
            content=f"Add {count} scenarios" + (f": {guidance}" if guidance else ""),
            client_request_id=client_request_id or f"extend-{uuid4().hex}",
            server_payload={"_origin": "extend", "_author_id": str(request.user.id)},
        )
        conversation_id = str(conversation.id)

        def schedule() -> None:
            try:
                schedule_conversation_runtime(conversation_id, base_url)
            except Exception:  # noqa: BLE001 - the queued request waits for recovery
                logger.exception(
                    "could not schedule the extend request conversation=%s",
                    conversation_id,
                )

        transaction.on_commit(schedule)
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(serialize_job(job, audience=viewer_audience(request)))

    def extend(self, request, pk) -> Response:
        """Chat 'Add scenarios' on a finished RL environment: add ``count`` new scenarios,
        steered by optional guidance, replaying the authored world. Rerun is a separate action."""
        import copy
        from uuid import uuid4

        from simulate.services.hosted_harness import HostedHarnessError

        organization = request_organization(request)
        workspace = request_workspace(request)
        if organization is None:
            return Response(
                {"detail": "Organization not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        count = int(request.validated_data["count"])
        guidance = str(request.validated_data.get("guidance") or "").strip()
        client_request_id = request.validated_data.get("client_request_id") or None

        terminal_states = {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }
        try:
            try:
                job_id = uuid.UUID(str(pk))
            except (TypeError, ValueError) as exc:
                raise HostedHarnessError(
                    "job_not_found",
                    "saved hosted harness job was not found",
                    status_code=404,
                ) from exc
            with transaction.atomic():
                from simulate.services.harness_usage import (
                    admit_harness_call_run,
                    lock_org_usage_admission,
                    require_harness_authoring,
                )

                lock_org_usage_admission(str(organization.id))
                job = (
                    HostedHarnessJob.no_workspace_objects.select_for_update(
                        of=("self",)
                    )
                    .select_related("environment")
                    .filter(id=job_id, organization=organization, workspace=workspace)
                    .first()
                )
                if job is None:
                    raise HostedHarnessError(
                        "job_not_found",
                        "saved hosted harness job was not found",
                        status_code=404,
                    )
                if job.state not in terminal_states:
                    raise HostedHarnessError(
                        "job_not_terminal",
                        "scenarios can be added only after the run finishes; it is "
                        f"{job.state}",
                        status_code=409,
                    )
                metadata = (job.payload or {}).get("metadata") or {}
                if not metadata.get("authoring_object_key"):
                    from simulate.services.public_benchmarks import (
                        is_public_benchmark_environment,
                    )

                    # A composition has no snapshot to replay: its workspace is assembled
                    # from its releases, so its builder adds them, as its chat does. A
                    # benchmark is locked, so its builder could never save them.
                    if (
                        job.environment_id is None
                        and metadata.get("release_composition")
                        and not is_public_benchmark_environment(job)
                    ):
                        require_harness_authoring(str(organization.id))
                        return self._extend_in_chat(
                            request, job, count, guidance, client_request_id
                        )
                    raise HostedHarnessError(
                        "extend_authoring_snapshot_missing",
                        "This run predates deterministic scenario reuse. Start one new "
                        "end-to-end run; its follow-ups can then add scenarios.",
                        status_code=409,
                    )
                from simulate.services.harness_environment import scenario_count
                from simulate.services.harness_versioning.drafts import drafts_apply

                require_harness_authoring(str(organization.id))
                if drafts_apply(job):
                    return self._extend_in_chat(
                        request, job, count, guidance, client_request_id
                    )
                # The rerun below would be refused; refuse before the request is saved.
                admit_harness_call_run(
                    job.environment or job,
                    as_harness_error=False,
                    exclude_job_id=job.id,
                    lock_already_held=True,
                )
                _refuse_paused_run(
                    job.environment or job,
                    rerun_of=job if job.environment_id is not None else None,
                )
                # Add relative to what the environment actually holds: the scenarios
                # registered by the last successful run are exactly what the saved authoring
                # archive contains (it is only re-frozen on success). ``job.scenario_count``
                # may still carry a target an earlier failed add never reached, or the
                # count of a suite an edit has since emptied: that suite holds none.
                existing = HostedHarnessScenario.no_workspace_objects.filter(
                    job=job
                ).count()
                new_count = scenario_count(job, registered=existing) + count
                if new_count > 200:
                    raise HostedHarnessError(
                        "scenario_limit_exceeded",
                        "a hosted run can contain at most 200 scenarios",
                        status_code=422,
                    )
                payload = copy.deepcopy(job.payload)
                meta = payload.setdefault("metadata", {})
                adjustments = list(meta.get("adjustments") or [])
                adjustments.append(
                    {
                        "adjustment_id": str(uuid4()),
                        "client_request_id": client_request_id,
                        "instruction": guidance,
                        "target_stage": "scenarios",
                        "scenario_delta": count,
                        "status": "pending",
                        "created_at": timezone.now().isoformat(),
                    }
                )
                meta["adjustments"] = adjustments
                # Consumed by the gateway launch: replay the frozen world but re-run
                # scenario-gen to reach the new total, steered by any guidance.
                meta["scenario_extend"] = {
                    "guidance": [guidance] if guidance else [],
                    "target_count": new_count,
                }
                payload["metadata"] = meta
                job.payload = payload
                job.scenario_count = new_count
                job.save(update_fields=["payload", "scenario_count", "updated_at"])
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        except Exception as exc:
            response = _usage_limit_response(exc)
            if response is not None:
                return response
            raise

        try:
            return Response(
                self.rerun_saved(
                    str(pk),
                    organization=organization,
                    workspace=workspace,
                    environment_values={},
                )
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)

    def source_upload(self, request) -> Response:
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_gateway import store_source_archive

        if (oversized := _oversized_upload(request)) is not None:
            return oversized
        if (unparsable := _unparsable_upload(request)) is not None:
            return unparsable
        organization = request_organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        def store(files, paths, name):
            # Storage outages and misconfiguration answer 503 JSON, not Django's HTML 500.
            # Log only type and S3 code: storage errors carry URLs and bucket names.
            try:
                stored = store_source_archive(organization, files, paths, name)
            except PrivateStorageConfigurationError as exc:
                logger.error(
                    "source_upload_storage_misconfigured error_type=%s",
                    type(exc).__name__,
                )
                raise HostedHarnessError(
                    "storage_configuration_error",
                    "File storage isn't configured correctly. Contact your administrator.",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                ) from exc
            except (MinioException, StorageTransportError) as exc:
                logger.error(
                    "source_upload_storage_unavailable error_type=%s code=%s",
                    type(exc).__name__,
                    getattr(exc, "code", None),
                )
                raise HostedHarnessError(
                    "storage_unavailable",
                    "Couldn't save the uploaded source because file storage is unavailable. Try again.",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    retryable=True,
                ) from exc
            # Not for the client.
            stored.pop("source_fingerprint")
            return stored

        if "archive" in request.FILES:
            return _receive_source_zip(request, store)
        files = request.FILES.getlist("files")
        paths = request.data.getlist("paths")
        if not files or len(files) != len(paths):
            return Response(
                {"detail": "one relative path is required per file"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        rejected = _rejected_archive_upload(files)
        if rejected is not None:
            return rejected
        # _unparsable_upload refused more than DATA_UPLOAD_MAX_NUMBER_FILES files.
        filtered_pairs = [
            (uploaded, raw_path)
            for uploaded, raw_path in zip(files, paths, strict=True)
            if not PREBUILD_SKIP_DIRS.intersection(
                str(raw_path or "").replace("\\", "/").split("/")
            )
        ]
        if not filtered_pairs:
            return Response(
                build_error_envelope(
                    "no uploadable source files remained after skipping ignored directories",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="empty_source_upload",
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        max_multipart_files = int(
            getattr(settings, "DATA_UPLOAD_MAX_NUMBER_FILES", 0) or 1000
        )
        if len(filtered_pairs) > max_multipart_files:
            return Response(
                build_error_envelope(
                    f"uploads support at most {max_multipart_files} "
                    "files; trim the folder to the agent's own source",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code=_SOURCE_FILE_LIMIT_CODE,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        files = [pair[0] for pair in filtered_pairs]
        paths = [pair[1] for pair in filtered_pairs]
        total = sum(int(getattr(uploaded, "size", 0) or 0) for uploaded in files)
        if total > _SOURCE_UPLOAD_MAX_BYTES:
            limit = _format_upload_limit(_SOURCE_UPLOAD_MAX_BYTES)
            return Response(
                {"detail": f"source may not exceed {limit}"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        try:
            result = store(
                files, paths, str(request.data.get("name") or "uploaded-agent")
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(result, status=status.HTTP_201_CREATED)

    def health(self) -> dict[str, Any]:
        from simulate.services.hosted_sandbox import (
            sandbox_provider_name,
            sandbox_runtime_reference,
            sandbox_supports_public_ingress,
        )

        provider = sandbox_provider_name()
        runtime_name, runtime_build_id = sandbox_runtime_reference()
        if provider == "e2b":
            configured = bool(
                getattr(settings, "E2B_API_KEY", "")
                and runtime_name
                and runtime_build_id
                and int(getattr(settings, "ALK_E2B_MAX_TTL_SECONDS", 0)) > 0
            )
        elif provider == "boxd":
            from simulate.services.hosted_sandbox.boxd import configuration_problem

            configured = configuration_problem() is None
        else:
            configured = bool(getattr(settings, "DAYTONA_API_KEY", "") and runtime_name)
        # Daytona and E2B expose callbacks through the platform relay; the provider-specific
        # traffic credential never reaches the guest. boxd takes no callbacks.
        public_ingress = sandbox_supports_public_ingress()
        health = {
            "configured": configured,
            "provider": provider,
            "sandbox_provider": provider,
            "public_ingress": public_ingress,
        }
        if not public_ingress:
            health["public_ingress_detail"] = (
                f"public callbacks are not supported on {provider} sandboxes"
            )
        return health

    def _job(self, request, pk, *, preview_cache=False):
        return _scoped_job(request, pk, preview_cache=preview_cache)


class SandboxHarnessProvider:
    """Thin HTTP proxy to an out-of-process ALK sandbox server.

    Accepts the same v1.6 request the Daytona provider does and maps it to the
    sandbox server's flat contract before forwarding.
    """

    name = "sandbox"

    def _client(self) -> HarnessSandboxClient:
        from simulate.services.harness_sandbox import HarnessSandboxClient

        return HarnessSandboxClient()

    # The sandbox server is shared by every organization on an install, and its job
    # list is not scoped. The platform records which organization and workspace
    # created each job (its saved environment row) and answers only for those.
    @staticmethod
    def _tenant_rows(request):
        from simulate.models import HarnessEnvironmentCredentials
        from simulate.services.harness_credentials import request_scope
        from tfc.middleware.workspace_context import get_current_workspace

        organization, workspace = request_scope(request)
        if organization is None:
            return HarnessEnvironmentCredentials.no_workspace_objects.none()
        if workspace is None:
            # Saving the row without a workspace lets the save hooks fill in the
            # request's current one (same organization only); read it back the same way.
            current = get_current_workspace()
            if current is not None and current.organization_id == organization.id:
                workspace = current
        return HarnessEnvironmentCredentials.no_workspace_objects.filter(
            organization=organization, workspace=workspace
        )

    @classmethod
    def _owns(cls, request, pk) -> bool:
        return bool(cls._tenant_rows(request).filter(harness_job_id=str(pk)).exists())

    @staticmethod
    def _job_id(item) -> str | None:
        if not isinstance(item, dict):
            return None
        job = item.get("job")
        value = (job.get("job_id") if isinstance(job, dict) else None) or item.get(
            "job_id"
        )
        return str(value) if value else None

    @staticmethod
    def _not_found() -> Response:
        return Response(
            build_error_envelope(
                "harness job not found", status_code=status.HTTP_404_NOT_FOUND
            ),
            status=status.HTTP_404_NOT_FOUND,
        )

    def rerun_saved(
        self,
        job_id: str,
        *,
        organization,
        workspace,
        environment_values: dict[str, str],
    ) -> dict[str, Any]:
        from simulate.services.harness_credentials import credentials_for_rerun

        client = self._client()
        saved_environment, secret_refs = credentials_for_rerun(
            job_id,
            organization=organization,
            client=client,
            environment_overrides=environment_values,
        )
        return client.rerun(
            job_id,
            {
                "environment_values": saved_environment,
                "secret_refs": secret_refs,
                "only": [],
            },
        )

    def run(self, request, pk) -> Response:
        return Response(
            build_error_envelope(
                "selected environment Runs require the hosted harness provider",
                status_code=status.HTTP_400_BAD_REQUEST,
                code="run_not_supported",
            ),
            status=status.HTTP_400_BAD_REQUEST,
        )

    def list_scenarios(self, request, pk) -> Response:
        return Response(
            {
                "error": "scenarios_not_supported",
                "message": "reading an authored suite is only available on the hosted provider",
            },
            status=status.HTTP_501_NOT_IMPLEMENTED,
        )

    def conversation_history(self, request, pk) -> Response:
        return Response(
            build_error_envelope(
                "reading back the builder chat is only available on the hosted provider",
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                code="conversation_history_not_supported",
            ),
            status=status.HTTP_501_NOT_IMPLEMENTED,
        )

    def scenario_coverage(self, request, pk) -> Response:
        return Response(
            {
                "error": "scenarios_not_supported",
                "message": "reading an authored suite is only available on the hosted provider",
            },
            status=status.HTTP_501_NOT_IMPLEMENTED,
        )

    def amend_scenarios(self, request, pk) -> Response:
        return Response(
            {
                "error": "amend_not_supported",
                "message": "editing an authored suite is only available on the hosted provider",
            },
            status=status.HTTP_501_NOT_IMPLEMENTED,
        )

    def extend(self, request, pk) -> Response:
        return Response(
            {
                "error": "extend_not_supported",
                "message": (
                    "adding scenarios is only available on the hosted (daytona) provider"
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    @staticmethod
    def _extract_environment_values(data: dict[str, Any]) -> dict[str, str]:
        secret_values = data.pop("credential_values", None) or {}
        return {
            str(alias): str(secret_value)
            for alias, secret_value in secret_values.items()
            if secret_value
        }

    @staticmethod
    def _flatten_source(
        data: dict[str, Any],
        *,
        environment_values: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        source = data["source"]
        agent = data["agent"]
        env_values = dict(environment_values or {})
        raw_secret_refs = agent.get("secret_refs", {}) or {}
        secret_refs = {
            alias: ref
            for alias, ref in raw_secret_refs.items()
            if alias not in env_values
        }
        flat: dict[str, Any] = {
            "scenario_count": data.get("scenario_count", 10),
            "seed": data.get("seed"),
            "connector": agent.get("connector", "auto"),
            "connector_config": agent.get("config", {}) or {},
            "secret_refs": secret_refs,
            "platform_run_id": data.get("platform_run_id"),
            "metadata": data.get("metadata", {}) or {},
        }
        if env_values:
            flat["environment_values"] = env_values
        kind = source["kind"]
        if kind == "github":
            flat["github_repository"] = source.get("repository")
            if source.get("ref"):
                flat["github_ref"] = source["ref"]
            if source.get("commit_sha"):
                flat["github_commit_sha"] = source["commit_sha"]
            if source.get("subfolder"):
                flat["github_subfolder"] = source["subfolder"]
                flat["metadata"] = {**flat["metadata"], "generic_harness_v1": True}
            flat["github_visibility"] = source.get("visibility", "public")
            if source.get("installation_id"):
                flat["github_installation_id"] = source["installation_id"]
        elif kind == "archive":
            flat["source_id"] = str(source["archive_artifact_id"])
        elif kind == "website":
            from simulate.services import url_gym

            flat["website"] = dict(source.get("website") or {})
            flat["metadata"] = {
                **flat["metadata"],
                **url_gym.dispatch_metadata(data),
            }
        else:  # remote — the sandbox server has no external-target mode
            raise _SandboxMappingError(
                f"source kind {kind!r} is not supported by the sandbox provider"
            )
        return {key: value for key, value in flat.items() if value is not None}

    @staticmethod
    def _resolve_github_commit_sha(
        data: dict[str, Any],
        *,
        organization_id: Any,
        workspace_id: Any,
    ) -> dict[str, Any]:
        """Resolve a GitHub source's ref to a full commit SHA before forwarding to
        the sandbox server, which requires ``github_commit_sha`` at intake."""
        source = data.get("source")
        if not isinstance(source, dict) or source.get("kind") != "github":
            return data
        if str(source.get("commit_sha") or "").strip():
            return data
        from simulate.services.agent_versions import branch_head_of

        resolved_sha = branch_head_of(organization_id, workspace_id, source)
        return {**data, "source": {**source, "commit_sha": resolved_sha}}

    def _materialize_secret_refs(
        self,
        secret_refs: dict[str, dict[str, Any]],
        *,
        organization,
        workspace=None,
    ) -> dict[str, dict[str, Any]]:
        from django.core.exceptions import ValidationError

        from simulate.models import HarnessCredentialFile
        from simulate.services.harness_credentials import (
            PLATFORM_FILE_MANAGER,
            materialize_secret_refs,
        )

        if not any(
            isinstance(ref, dict) and ref.get("manager") == PLATFORM_FILE_MANAGER
            for ref in secret_refs.values()
        ):
            return dict(secret_refs)
        if organization is None:
            raise _SandboxMappingError(
                "an organization is required to resolve uploaded credential files"
            )
        try:
            return materialize_secret_refs(
                secret_refs,
                organization=organization,
                workspace=workspace,
                client=self._client(),
            )
        except (HarnessCredentialFile.DoesNotExist, ValidationError, ValueError):
            raise _SandboxMappingError(
                "uploaded credential file reference was not found"
            ) from None

    def create(self, request) -> Response:
        from simulate.services.harness_credentials import (
            request_scope,
            save_environment_credentials,
        )
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )
        from simulate.services.hosted_harness import HostedHarnessError

        organization, workspace = request_scope(request)
        if organization is None:
            return Response(
                build_error_envelope("an organization is required"),
                status=status.HTTP_400_BAD_REQUEST,
            )
        refused = _refuse_browser_on_sandbox(request.validated_data)
        if refused is not None:
            return refused
        try:
            payload_data = self._resolve_github_commit_sha(
                request.validated_data,
                organization_id=organization.id,
                workspace_id=getattr(workspace, "id", None),
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        environment_values = self._extract_environment_values(payload_data)
        if environment_values:
            agent = payload_data.get("agent")
            if isinstance(agent, dict) and agent.get("secret_refs"):
                agent["secret_refs"] = {
                    alias: ref
                    for alias, ref in agent["secret_refs"].items()
                    if alias not in environment_values
                }
        try:
            payload = self._flatten_source(
                payload_data, environment_values=environment_values
            )
            durable_secret_refs = dict(payload.get("secret_refs") or {})
            payload["secret_refs"] = self._materialize_secret_refs(
                durable_secret_refs,
                organization=organization,
                workspace=workspace,
            )
            result = self._client().submit(payload)
            job_id = self._job_id(result)
            if job_id:
                try:
                    save_environment_credentials(
                        job_id,
                        environment_values=environment_values,
                        secret_refs=durable_secret_refs,
                        organization=organization,
                        workspace=workspace,
                    )
                except Exception:
                    # A job nobody can see is no use: stop it and say so plainly.
                    logger.exception(
                        "sandbox_harness_job_unrecorded", extra={"job_id": job_id}
                    )
                    try:
                        self._client().cancel(job_id)
                    except Exception:
                        logger.exception(
                            "sandbox_harness_job_cancel_failed",
                            extra={"job_id": job_id},
                        )
                    return Response(
                        build_error_envelope(
                            "the job could not be recorded; it was cancelled",
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        ),
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
        except _SandboxMappingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except HarnessSandboxRejected as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        except HarnessSandboxUnavailable as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        return Response(result, status=status.HTTP_202_ACCEPTED)

    def list(self, request) -> Response:
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )

        owned = set(self._tenant_rows(request).values_list("harness_job_id", flat=True))
        try:
            jobs = self._client().list_jobs()
        except HarnessSandboxRejected as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        except HarnessSandboxUnavailable as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        return Response([job for job in jobs or [] if self._job_id(job) in owned])

    def preflight(self, request) -> Response:
        from simulate.services.harness_credentials import request_scope
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )
        from simulate.services.hosted_harness import HostedHarnessError

        # The check reads the submitted values through refs the sandbox server can
        # resolve; they are for this check only, so the rows go once it answers.
        minted: list = []
        refused = _refuse_browser_on_sandbox(request.validated_data)
        if refused is not None:
            return refused
        organization, workspace = request_scope(request)
        try:
            resolved_data = self._resolve_github_commit_sha(
                request.validated_data,
                organization_id=getattr(organization, "id", None),
                workspace_id=getattr(workspace, "id", None),
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        try:
            refused = _mint_sandbox_values(request, minted)
        except Exception:
            _remove_minted_values(minted)
            raise
        if refused is not None:
            return refused
        payload_data = (
            {**request.validated_data, "source": resolved_data["source"]}
            if "source" in resolved_data
            else request.validated_data
        )
        try:
            payload = self._flatten_source(payload_data)
            payload["secret_refs"] = self._materialize_secret_refs(
                payload.get("secret_refs") or {},
                organization=organization,
                workspace=workspace,
            )
            report = self._client().preflight(payload)
        except _SandboxMappingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except HarnessSandboxRejected as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        except HarnessSandboxUnavailable as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        finally:
            _remove_minted_values(minted)
        return Response(_sandbox_preflight_body(payload_data, report))

    def retrieve(self, request, pk) -> Response:
        if (getattr(request, "validated_query_data", None) or {}).get(
            "events_after"
        ) is not None:
            return Response(
                build_error_envelope(
                    "reading only new builder chat events is only available on the hosted provider",
                    status_code=status.HTTP_501_NOT_IMPLEMENTED,
                    code="events_after_not_supported",
                ),
                status=status.HTTP_501_NOT_IMPLEMENTED,
            )
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )

        if not self._owns(request, pk):
            return self._not_found()
        try:
            return Response(self._client().get(str(pk)))
        except HarnessSandboxRejected as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        except HarnessSandboxUnavailable as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

    def cancel(self, request, pk) -> Response:
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )

        if not self._owns(request, pk):
            return self._not_found()
        try:
            return Response(self._client().cancel(str(pk)))
        except HarnessSandboxRejected as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        except HarnessSandboxUnavailable as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

    def adjust(self, request, pk) -> Response:
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )

        if not self._owns(request, pk):
            return self._not_found()
        try:
            return Response(self._client().adjust(str(pk), request.validated_data))
        except HarnessSandboxRejected as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status_code),
                status=exc.status_code,
            )
        except HarnessSandboxUnavailable as exc:
            return Response(
                build_error_envelope(
                    str(exc), status_code=status.HTTP_503_SERVICE_UNAVAILABLE
                ),
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    def send_message(self, request, pk) -> Response:
        return Response(
            {
                "error": "conversation_not_supported",
                "message": (
                    "hosted conversations are available only on the daytona provider"
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    def source_upload(self, request) -> Response:
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )

        if (oversized := _oversized_upload(request)) is not None:
            return oversized
        if (unparsable := _unparsable_upload(request)) is not None:
            return unparsable
        if "archive" in request.FILES:
            try:
                return _receive_source_zip(request, self._client().upload_source)
            except HarnessSandboxRejected as exc:
                return Response(
                    build_error_envelope(str(exc), status_code=exc.status_code),
                    status=exc.status_code,
                )
            except HarnessSandboxUnavailable as exc:
                return Response(
                    build_error_envelope(
                        str(exc), status_code=status.HTTP_503_SERVICE_UNAVAILABLE
                    ),
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        files = request.FILES.getlist("files")
        paths = request.data.getlist("paths")
        if not files or len(files) != len(paths):
            return Response(
                {"detail": "one relative path is required per file"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        rejected = _rejected_archive_upload(files)
        if rejected is not None:
            return rejected
        try:
            result = self._client().upload_source(
                files, paths, str(request.data.get("name") or "uploaded-agent")
            )
        except HarnessSandboxRejected as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        except HarnessSandboxUnavailable as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        return Response(result, status=status.HTTP_201_CREATED)

    def health(self) -> dict[str, Any]:
        from simulate.services.harness_sandbox import (
            HarnessSandboxRejected,
            HarnessSandboxUnavailable,
        )

        client = self._client()
        try:
            client.health()
            # /health needs no token, so an authenticated read follows: the server
            # refuses a wrong or missing token there, as it does on every real call.
            client.list_jobs()
            configured = True
        except (HarnessSandboxRejected, HarnessSandboxUnavailable):
            configured = False
        return {"configured": configured, "provider": "sandbox", "url": client.base_url}


class _SandboxMappingError(RuntimeError):
    pass


LIFECYCLE_FILTERS = frozenset(
    {"draft", "validated", "active", "archived", "source_changed", "kept_as_written"}
)


def _lifecycle_for_list(
    job: HostedHarnessJob, params: Any
) -> ListLifecycle | Response | None:
    """The lifecycle of every case on the pair in view (the defaults unless the query names
    versions, the agent's included), or ``None`` for an environment that is not versioned.
    A refusal is the same body every harness refusal has."""
    from simulate.services.harness_scenario_actions import resolve_versions
    from simulate.services.harness_scenario_lifecycle import scenario_lifecycle
    from simulate.services.hosted_harness import HostedHarnessError

    if not job.suite_version_id or not job.environment_version_id:
        return None
    wanted = params.get("lifecycle") or ""
    try:
        if wanted and wanted not in LIFECYCLE_FILTERS:
            raise HostedHarnessError(
                "lifecycle_invalid",
                f"lifecycle must be one of {', '.join(sorted(LIFECYCLE_FILTERS))}",
                status_code=400,
            )
        agent, environment_version, suite = resolve_versions(job, params)
    except HostedHarnessError as refused:
        return Response(refused.as_dict(), status=refused.status_code)
    views = scenario_lifecycle(
        job,
        suite_version=suite,
        environment_version=environment_version,
        agent_version_id=agent.id if agent is not None else None,
    )
    archived_rows = list(
        HostedHarnessScenario.no_workspace_objects.filter(
            job=job, archived_at__isnull=False, deleted=False
        ).order_by("-archived_at")
    )
    from simulate.services.harness_scenario_lifecycle import archived_view

    archived = [
        archived_view(row.archived_at, row.archive_reason) for row in archived_rows
    ]
    archived_keys = {row.scenario_key for row in archived_rows}
    from simulate.services.harness_scenario_sources import resolve
    from simulate.services.harness_versioning.drafts import open_draft

    def resolve_draft_sources(
        by_key: dict[str, list[Any]],
    ) -> dict[str, list[SourceView]]:
        # An unsaved case may cite a file the unsaved environment adds (a policy upload).
        return resolve(
            job, open_draft(job, "environment") or environment_version, by_key
        )

    return ListLifecycle(
        wanted=wanted,
        suite=suite,
        resolve_sources=resolve_draft_sources,
        views={key: view for key, view in views.items() if key not in archived_keys},
        archived=archived,
        archived_rows=archived_rows,
        archived_views=dict(
            zip([row.scenario_key for row in archived_rows], archived, strict=True)
        ),
    )


def _matches(view: LifecycleView, wanted: str) -> bool:
    if wanted == "source_changed":
        return bool(view["source_changed"])
    return view["state"] == wanted


def _narrow_by_lifecycle(
    job, queryset, drafted, lifecycle, params, *, must_pass_filter: bool | None = None
):
    """Narrow the list's source before paging: archived rows only on request, else by state."""
    from simulate.services.harness_scenario_lifecycle import (
        DRAFT_CHANGES,
        in_draft_view,
    )
    from simulate.services.harness_scenarios import ScenarioRows, as_member

    if lifecycle is None:
        return queryset, drafted
    wanted = lifecycle["wanted"]
    archived_keys = set(lifecycle["archived_views"])
    if wanted == "archived":
        from simulate.services.harness_scenario_actions import archived_snapshot

        rows = ScenarioRows()
        for row in lifecycle["archived_rows"]:
            content, _ = archived_snapshot(row)
            rows.append(as_member(row, content) if content else row)
        return rows, None
    if isinstance(must_pass_filter, bool):
        want_must_pass: bool | None = must_pass_filter
    else:
        must_pass_raw = str(params.get("must_pass") or "").strip().lower()
        want_must_pass = (
            must_pass_raw == "true" if must_pass_raw in {"true", "false"} else None
        )
    if drafted is not None:
        kept = ScenarioRows(
            one
            for one in drafted
            if one.scenario_key not in archived_keys
            and (
                not wanted
                or _matches(
                    in_draft_view()
                    if _draft_row_is_in_draft(
                        getattr(one, "draft_change", None),
                        behavioural_change=getattr(
                            one, "draft_behavioural_change", True
                        ),
                    )
                    else lifecycle["views"].get(one.scenario_key) or in_draft_view(),
                    wanted,
                )
            )
            and (
                want_must_pass is None
                or _effective_draft_must_pass(one, lifecycle, DRAFT_CHANGES)
                is want_must_pass
            )
        )
        kept.draft = drafted.draft
        return kept, kept
    queryset = queryset.exclude(archived_at__isnull=False)
    if wanted:
        matching = [
            key for key, view in lifecycle["views"].items() if _matches(view, wanted)
        ]
        queryset = queryset.filter(scenario_key__in=matching)
    if want_must_pass is not None:
        matching_must_pass_keys = [
            key
            for key, view in lifecycle["views"].items()
            if bool(view.get("must_pass")) is want_must_pass
        ]
        queryset = queryset.filter(scenario_key__in=matching_must_pass_keys)
    return queryset, drafted


def _effective_draft_must_pass(
    row: HostedHarnessScenario,
    lifecycle: ListLifecycle,
    draft_changes: frozenset[str],
) -> bool:
    if getattr(row, "draft_change", None) in draft_changes:
        return bool(getattr(row, "draft_must_pass", False))
    view = lifecycle["views"].get(row.scenario_key)
    if view is not None:
        return bool(view.get("must_pass"))
    return bool(getattr(row, "draft_must_pass", False))


def _suite_names_by_key(job, scenario_keys) -> dict[str, list[str]]:
    """Named-suite names for each scenario key, for the suite grouping's totals."""
    from simulate.selectors.harness_named_suites import page_named_suite_members

    names: dict[str, list[str]] = {}
    for member in page_named_suite_members(
        environment=job, scenario_keys=scenario_keys
    ):
        names.setdefault(member.scenario_key, []).append(member.named_suite.name)
    return names


def _draft_row_is_in_draft(
    draft_change: str | None,
    *,
    behavioural_change: bool = True,
) -> bool:
    """Whether a draft change invalidates an existing proof until re-validated and saved.

    Added scenarios are always unproved; edits to existing scenarios only drop to
    draft when behavioural/proof fields changed (not metadata-only edits such as
    ``must_pass``, ``name``, or ``sources``).
    """
    from simulate.services.harness_scenario_lifecycle import DRAFT_CHANGES

    if draft_change == "added":
        return True
    if draft_change in DRAFT_CHANGES:
        return behavioural_change
    return False


def _effective_lifecycle_views(
    lifecycle: ListLifecycle,
    drafted: Any,
) -> dict[str, LifecycleView]:
    """Overlay unsaved draft rows onto published lifecycle views for must-pass rollups."""
    if drafted is None:
        return lifecycle["views"]
    from simulate.services.harness_scenario_lifecycle import (
        DRAFT_CHANGES,
        in_draft_view,
    )

    archived_keys = set(lifecycle["archived_views"])
    effective_views: dict[str, LifecycleView] = {}
    for row in drafted:
        key = row.scenario_key
        if key in archived_keys:
            continue
        draft_change = getattr(row, "draft_change", None)
        if _draft_row_is_in_draft(
            draft_change,
            behavioural_change=getattr(row, "draft_behavioural_change", True),
        ):
            draft_view = in_draft_view()
            draft_view["must_pass"] = bool(getattr(row, "draft_must_pass", False))
            effective_views[key] = draft_view
        else:
            existing_view = lifecycle["views"].get(key)
            if existing_view is not None:
                if draft_change in DRAFT_CHANGES:
                    updated_view = cast("LifecycleView", dict(existing_view))
                    updated_view["must_pass"] = bool(
                        getattr(row, "draft_must_pass", False)
                    )
                    effective_views[key] = updated_view
                else:
                    effective_views[key] = existing_view
            else:
                draft_view = in_draft_view()
                draft_view["must_pass"] = bool(getattr(row, "draft_must_pass", False))
                effective_views[key] = draft_view
    return effective_views


def _with_lifecycle(
    row: dict[str, Any],
    lifecycle: ListLifecycle | None,
    *,
    draft_sources: list[Any] | None = None,
    draft_must_pass: bool | None = None,
    draft_negative_controls: list[dict[str, Any]] | None = None,
    draft_behavioural_change: bool = True,
) -> dict[str, Any]:
    from simulate.services.harness_scenario_lifecycle import (
        DRAFT_CHANGES,
        in_draft_view,
    )

    if lifecycle is None:
        return {**row, "lifecycle": None}
    key = row["scenario_key"]
    draft_change = row.get("draft_change")
    if key in lifecycle["archived_views"]:
        view = lifecycle["archived_views"][key]
    elif _draft_row_is_in_draft(
        draft_change, behavioural_change=draft_behavioural_change
    ):
        view = in_draft_view()
        if draft_must_pass is not None:
            view["must_pass"] = bool(draft_must_pass)
        if draft_negative_controls is not None:
            view["negative_controls"] = [
                cast("NegativeControl", dict(control))
                for control in draft_negative_controls
            ]
        if draft_sources:
            # An unsaved case still shows what it cites, read against the version in view.
            view["sources"] = list(
                lifecycle["resolve_sources"]({key: draft_sources}).get(key) or []
            )
    else:
        existing_view = lifecycle["views"].get(key)
        if existing_view is not None:
            if draft_change in DRAFT_CHANGES:
                view = cast("LifecycleView", dict(existing_view))
                if draft_must_pass is not None:
                    view["must_pass"] = bool(draft_must_pass)
                if draft_sources is not None:
                    view["sources"] = (
                        list(
                            lifecycle["resolve_sources"]({key: draft_sources}).get(key)
                            or []
                        )
                        if draft_sources
                        else []
                    )
            else:
                view = existing_view
        else:
            view = in_draft_view()
            if draft_must_pass is not None:
                view["must_pass"] = bool(draft_must_pass)
            if draft_negative_controls is not None:
                view["negative_controls"] = [
                    cast("NegativeControl", dict(control))
                    for control in draft_negative_controls
                ]
    return {**row, "lifecycle": view}


def _store_edited_sources(
    job: HostedHarnessJob, document: dict[str, Any], sources: list[Any]
) -> None:
    """Resolve an edited case's file sources once, against the default environment version."""
    from simulate.models import HarnessEnvironmentVersion
    from simulate.services.harness_scenario_sources import stored_file_results

    key = str(document.get("scenario_key") or "")
    version = (
        HarnessEnvironmentVersion._base_manager.filter(
            id=job.environment_version_id
        ).first()
        if job.environment_version_id
        else None
    )
    results = stored_file_results(
        sources, archive_key=getattr(version, "archive_object_key", None)
    )
    HostedHarnessScenario.no_workspace_objects.filter(job=job, scenario_key=key).update(
        sources=[dict(one) for one in sources if one.get("kind") != "file"] + results
    )


def _same_field_value(document: dict[str, Any], field: str, value: Any) -> bool:
    """Whether a scenario already holds this value for the field, compared as JSON."""
    if field not in document:
        return False
    held = json.dumps(document[field], sort_keys=True, default=str)
    return held == json.dumps(value, sort_keys=True, default=str)


SCENARIO_MAX_TURNS_MIN = 2
SCENARIO_MAX_TURNS_MAX = 20
SCENARIO_BACKGROUND_NOISE_BEDS = frozenset(
    {
        "street",
        "vehicle",
        "transit",
        "airport",
        "retail",
        "office",
        "home",
        "hospital",
        "outdoors",
        "crowd",
    }
)


def _scenario_value_problem(field: str, value: Any) -> str | None:
    """Why a scenario field cannot take this value, or None when it can.

    Checked here because the harness's own scenario checks are not installed on the
    web backend, and a document the runner cannot load must not be saved.
    """
    if field == "max_turns":
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not (SCENARIO_MAX_TURNS_MIN <= value <= SCENARIO_MAX_TURNS_MAX)
        ):
            return (
                f"max_turns must be a whole number between "
                f"{SCENARIO_MAX_TURNS_MIN} and {SCENARIO_MAX_TURNS_MAX}"
            )
    elif field == "keywords":
        if not isinstance(value, list) or not all(
            isinstance(one, str) for one in value
        ):
            return "keywords must be a list of words"
    elif field == "background_noise":
        if isinstance(value, bool):
            return None
        if not isinstance(value, str) or value not in SCENARIO_BACKGROUND_NOISE_BEDS:
            beds = ", ".join(sorted(SCENARIO_BACKGROUND_NOISE_BEDS))
            return f"background_noise must be a boolean or one of: {beds}"
    elif field == "tests":
        from simulate.services.harness_source_citations import visible_tests

        if not isinstance(value, str) or not visible_tests(value).strip():
            return "tests must say what the scenario checks"
    return None


def uncovered_levels(job: HostedHarnessJob) -> UncoveredLevels:
    """The levels the build planned that no scenario uses, from the default suite's coverage.json."""
    from simulate.models import HarnessSuiteVersion

    documents = (
        HarnessSuiteVersion._base_manager.filter(id=job.suite_version_id)
        .values_list("documents", flat=True)
        .first()
        if job.suite_version_id
        else None
    ) or {}
    coverage = documents.get("coverage") if isinstance(documents, dict) else None
    axes = coverage.get("axes") if isinstance(coverage, dict) else None
    if not isinstance(axes, dict):
        return UncoveredLevels(uncovered=[], coverage_recorded=False)
    return UncoveredLevels(
        uncovered=[
            UncoveredLevel(axis=str(axis), level=str(level))
            for axis, entry in axes.items()
            if isinstance(entry, dict)
            for level in entry.get("unused") or []
        ],
        coverage_recorded=True,
    )
