"""Shared helpers for MCP usage tracking (used by both transport.py and mcp_app.py)."""

import hashlib
import json
import re
import uuid
from functools import lru_cache

import structlog

from mcp_server.exceptions import SessionRevokedError
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord
from tfc.capabilities.optimization import allows_unlicensed_run_tool
from tfc.ee_gating import FeatureUnavailable, check_ee_feature

logger = structlog.get_logger(__name__)


def owned_connections(user, organization):
    """Owner + tenant boundary, including legacy NULL-workspace rows.

    Workspace compatibility/default-manager rules are not an ownership check.
    Callers may further narrow this queryset, but may never omit either owner.
    """
    queryset = MCPConnection.no_workspace_objects.all()
    if not user or not user.is_authenticated or not organization:
        return queryset.none()
    return queryset.filter(user=user, organization=organization, deleted=False)


class MCPConnectionOrganizationConflictError(ValueError):
    """Raised when a (user, workspace) MCPConnection belongs to another organization."""


def get_or_create_connection(user, organization, workspace, *, connection_mode="stdio"):
    """Get or create an MCPConnection for the given user, organization, and workspace.

    When ``workspace`` is set, looks up by the same ``(user, workspace)`` key as
    ``unique_mcp_connection_per_user_workspace`` so a row belonging to another
    organization raises ``MCPConnectionOrganizationConflictError`` rather than
    colliding with an unhandled ``IntegrityError``.
    """
    from django.db import IntegrityError, transaction

    if workspace is None:
        lookup = {
            "user": user,
            "organization": organization,
            "workspace__isnull": True,
            "deleted": False,
        }
    else:
        lookup = {
            "user": user,
            "workspace": workspace,
            "deleted": False,
        }

    connection = (
        MCPConnection.no_workspace_objects.filter(**lookup)
        .order_by("created_at", "pk")
        .first()
    )
    if connection is None:
        try:
            with transaction.atomic():
                connection = MCPConnection.no_workspace_objects.create(
                    user=user,
                    organization=organization,
                    workspace=workspace,
                    connection_mode=connection_mode,
                )
        except IntegrityError:
            connection = (
                MCPConnection.no_workspace_objects.filter(**lookup)
                .order_by("created_at", "pk")
                .first()
            )
            if connection is None:
                raise
    if workspace is not None and connection.organization_id != organization.id:
        raise MCPConnectionOrganizationConflictError(
            "MCPConnection for this user and workspace belongs to another organization"
        )
    try:
        with transaction.atomic():
            MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)
    except IntegrityError:
        MCPToolGroupConfig.no_workspace_objects.get(connection=connection)
    return connection


STREAMABLE_HTTP_REUSE_WINDOW_MINUTES = 30


def _parse_session_uuid(session_id) -> uuid.UUID | None:
    if session_id is None:
        return None
    if isinstance(session_id, uuid.UUID):
        return session_id
    try:
        return uuid.UUID(str(session_id))
    except (TypeError, ValueError):
        return None


def _has_recently_revoked_http_session(connection, *, now=None) -> bool:
    """Return whether the latest streamable_http session was revoked in-window."""
    from datetime import timedelta

    from django.utils import timezone

    resolved_now = timezone.now() if now is None else now
    cutoff = resolved_now - timedelta(minutes=STREAMABLE_HTTP_REUSE_WINDOW_MINUTES)
    sessions = MCPSession.objects.filter(
        connection=connection,
        transport="streamable_http",
    )
    if sessions.filter(status="active", last_activity_at__gte=cutoff).exists():
        return False
    latest = sessions.order_by("-started_at", "-pk").first()
    if latest is None or latest.status != "revoked":
        return False
    revoked_at = latest.ended_at or latest.last_activity_at
    return bool(revoked_at >= cutoff)


def is_session_revoked(connection, session_id=None, *, transport="stdio") -> bool:
    """Return whether a tool call targets a revoked MCPSession for ``connection``.

    Explicitly naming a revoked ``session_id`` for ``connection`` is always
    refused. For stateless ``streamable_http`` calls without a ``session_id``,
    a recently revoked latest HTTP session within the reuse window is refused
    rather than silently replaced. Omitting ``session_id`` on ``stdio`` starts
    a fresh session under normal authorization.
    """
    parsed_id = _parse_session_uuid(session_id)
    if parsed_id is not None:
        return MCPSession.objects.filter(
            pk=parsed_id,
            connection=connection,
            status="revoked",
        ).exists()
    if transport == "streamable_http":
        return _has_recently_revoked_http_session(connection)
    return False


def get_existing_session(connection, session_id, transport="stdio"):
    """Return an existing non-revoked MCPSession without allocating a new row."""
    parsed_id = _parse_session_uuid(session_id)
    if parsed_id is None:
        return None
    return (
        MCPSession.objects.filter(
            pk=parsed_id,
            connection=connection,
            transport=transport,
        )
        .exclude(status="revoked")
        .first()
    )


def get_or_create_session(connection, session_id=None, transport="stdio"):
    """Get or create an MCPSession.

    Explicitly naming a revoked session for ``connection`` raises
    ``SessionRevokedError`` rather than reusing or silently replacing it.
    Omitting ``session_id`` on ``stdio`` starts a new session under normal
    authorization because session revocation invalidates that session ID, not
    its connection or credential.

    For stateless transports (``streamable_http``), reuses the most recent
    active session for the same connection within the 30-minute reuse window
    and raises ``SessionRevokedError`` if the latest HTTP session was revoked
    within that window rather than silently creating a replacement.
    """
    from datetime import timedelta

    from django.db import transaction
    from django.db.models import Exists, OuterRef, Q
    from django.db.models.functions import Greatest
    from django.utils import timezone

    parsed_id = _parse_session_uuid(session_id)
    if (
        parsed_id is not None
        and MCPSession.objects.filter(
            pk=parsed_id,
            connection=connection,
            status="revoked",
        ).exists()
    ):
        raise SessionRevokedError("Session has been revoked")

    sessions = MCPSession.objects.filter(connection=connection, transport=transport)
    session = sessions.filter(pk=parsed_id).first() if parsed_id else None
    if transport != "streamable_http":
        if session:
            if session.status == "disconnected":
                session.status = "active"
                session.save(update_fields=["status", "last_activity_at"])
            return session
        return _create_session(connection, transport)

    if session and session.status not in ("active", "disconnected"):
        return session

    now = timezone.now()
    cutoff = now - timedelta(minutes=STREAMABLE_HTTP_REUSE_WINDOW_MINUTES)
    active = sessions.filter(status="active")
    reusable = active.filter(last_activity_at__gte=cutoff)
    with transaction.atomic():
        if session:
            replacement = active.exclude(pk=session.pk).filter(
                started_at__gte=session.started_at
            )
            sessions.filter(
                ~Exists(replacement), pk=session.pk, status=session.status
            ).update(
                status="active",
                ended_at=None,
                last_activity_at=Greatest("last_activity_at", now),
            )

        # Close idle sessions and any duplicates left alongside the newest
        # reusable session. Break start-time ties consistently across callers.
        newer = reusable.filter(
            Q(started_at__gt=OuterRef("started_at"))
            | Q(started_at=OuterRef("started_at"), pk__gt=OuterRef("pk"))
        )
        active.filter(Q(last_activity_at__lt=cutoff) | Exists(newer)).update(
            status="disconnected", ended_at=now
        )
        # A competing admission may have replaced an idle session while the
        # update waited for its row lock.
        recent = reusable.order_by("-started_at", "-pk").first()
        if recent and active.filter(pk=recent.pk).update(
            last_activity_at=Greatest("last_activity_at", now)
        ):
            recent.last_activity_at = max(recent.last_activity_at, now)
            return recent
        if parsed_id is None and _has_recently_revoked_http_session(
            connection, now=now
        ):
            raise SessionRevokedError("Session has been revoked")
        return _create_session(connection, transport)


def _create_session(connection, transport):
    return MCPSession.objects.create(
        connection=connection,
        user=connection.user,
        organization=connection.organization,
        workspace=connection.workspace,
        transport=transport,
    )


def get_enabled_tools(connection):
    """Get the set of enabled tool names for a connection."""
    if not getattr(connection, "is_active", True) or getattr(
        connection, "deleted", False
    ):
        return set()

    from mcp_server.generated_registry import registry

    try:
        config = connection.tool_config
    except MCPToolGroupConfig.DoesNotExist:
        config, _ = MCPToolGroupConfig.no_workspace_objects.get_or_create(
            connection=connection
        )

    enabled_groups = config.enabled_groups
    disabled_tools = set(config.disabled_tools or [])
    entitled = {}

    def has_entitlement(feature):
        # The same check the tool's REST view makes, so a tool the plan lacks
        # is neither listed nor callable. A denial, including an entitlement
        # service that cannot answer, hides the tool.
        if feature not in entitled:
            try:
                check_ee_feature(feature, org_id=str(connection.organization_id))
                entitled[feature] = True
            except FeatureUnavailable:
                entitled[feature] = False
        return entitled[feature]

    enabled_tool_names = set()
    for tool in registry.list_all():
        if (
            tool.group in enabled_groups
            and tool.name not in disabled_tools
            and tool.is_available()
            and tool.is_switched_on()
            and (
                tool.entitlement is None
                or allows_unlicensed_run_tool(tool.name, tool.entitlement)
                or has_entitlement(tool.entitlement)
            )
        ):
            enabled_tool_names.add(tool.name)

    return enabled_tool_names


class _UUIDEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, uuid.UUID):
            return str(obj)
        # Tool params may arrive as Pydantic model instances (FastMCP validates
        # nested fields like render_widget's WidgetConfig into model objects),
        # which json can't serialize natively.
        from pydantic import BaseModel as _PydanticBaseModel

        if isinstance(obj, _PydanticBaseModel):
            return obj.model_dump(mode="json")
        # Last-resort fallback so usage recording never crashes a tool call.
        try:
            return super().default(obj)
        except TypeError:
            return str(obj)


REDACTED = "[Filtered]"

# The tool-argument check in the executor starts its error text with this.
ARGUMENT_ERROR_PREFIX = "Invalid tool arguments: "
# What both transports store for a failure on our side; it quotes nothing.
UNEXPECTED_ERROR = "Tool execution failed"
# Tools whose ``files`` argument carries whole file texts.
FILE_TEXT_TOOLS = frozenset({"publish_skill", "submit_epoch_attempt"})
# Past records are only rewritten for this tool; see scrub_publish_skill_usage_records.
SCRUBBED_TOOLS = frozenset({"publish_skill"})
# Arguments that carry what somebody said, wrote or stored: conversations, rows,
# notes, prompts. A usage record keeps their type, count, size and sha256, at any
# depth and for every tool.
CONTENT_KEYS = frozenset(
    {
        "arguments",
        "body_template",
        "code",
        "content",
        "criteria",
        "diagnosis_override",
        "instructions",
        "item_notes",
        "messages",
        "new_value",
        "notes",
        "openapi_spec",
        "persona",
        "prompt",
        "reason",
        "rows",
        "summary",
        "system_prompt",
        "task_description",
        "test_focus",
        "text",
        "tool_calls",
        "transcripts",
        "user_sim",
    }
)
_ACTOR_CONTENT = frozenset(
    {
        "escalate_when",
        "facts",
        "fallback",
        "fallback_arguments",
        "goal",
        "may_agree",
        "private",
        "role",
        "stop_when",
        "style",
        "where",
        "words",
    }
)
# The same for names that are ordinary settings in other tools.
TOOL_CONTENT_KEYS = {
    "accept_environment_actor_unresolved": frozenset({"policy"}),
    "add_annotation_queue_items": frozenset({"metadata"}),
    "amend_environment_scenarios": frozenset({"value"}),
    "create_environment_actor": _ACTOR_CONTENT,
    "create_experiment": frozenset({"card", "value"}),
    "create_prompt_with_text": frozenset({"prompt_config", "variable_names"}),
    "create_rl_run": frozenset({"task_specs"}),
    "run_evaluation": frozenset({"mapping", "params"}),
    "run_prompt": frozenset({"variable_names"}),
    "submit_annotation": frozenset({"value"}),
    "test_evaluation": frozenset({"choices", "config"}),
    "update_environment_actor": _ACTOR_CONTENT,
    "validate_environment_actor": _ACTOR_CONTENT,
}
# Whatever its name, a longer string is stored as its length and sha256.
MAX_KEPT_CHARS = 500
_MAX_KEPT_NAME_CHARS = 100
# Argument names such a tool does not define are never stored, only counted
# under this key: a name can itself be text or a key.
FILTERED_NAMES_KEY = "[Filtered names]"


def _param_name(key: object) -> str:
    return str(key).lower().replace("-", "_")


def _secret_param(key: object) -> bool:
    from tfc.logging.sentry import SENSITIVE_KEY_SUBSTRINGS
    from tfc.telemetry.middleware import PRIVATE_SEARCH_PARAMS

    name = _param_name(key)
    return any(
        part in name
        for part in (
            *SENSITIVE_KEY_SUBSTRINGS,
            *PRIVATE_SEARCH_PARAMS,
            "credential",
            "headers",
            "config_json",
        )
    )


def _is_uuid_string(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _plain_identifier_or_count(key: object, value: object) -> bool:
    """Whether a name Sentry treats as sensitive holds an ordinary MCP value.

    Token counts, candidate ids and the version-id map of a candidate pair are
    not credentials, but only when the value has the expected shape.
    """
    name = _param_name(key)
    if name in ("max_tokens", "min_tokens"):
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "candidate_id":
        return _is_uuid_string(value)
    if name == "candidates":
        return (
            isinstance(value, dict)
            and bool(value)
            and all(_is_uuid_string(item) for item in value.values())
        )
    return False


def _value_map_param(key: object) -> bool:
    # One rule for usage records and Sentry, so neither keeps what the other drops.
    from tfc.logging.sentry import is_value_map_key

    return is_value_map_key(key)


def is_redacted_param(key: object) -> bool:
    """Whether a parameter's value is kept out of audit records and error text."""
    return _value_map_param(key) or _secret_param(key)


def redact_params(value: object) -> object:
    """Filter credentials whole, and every value of an env or values map, at any depth."""
    if isinstance(value, dict):
        redacted: dict[object, object] = {}
        for key, item in value.items():
            if _value_map_param(key) and type(item) in (int, float, bool):
                # ``{"environment": 1}`` is a revision of an environment. A map of
                # values that code reads is a dict, and a secret is a text.
                redacted[key] = item
            elif _value_map_param(key):
                redacted[key] = (
                    dict.fromkeys(item, REDACTED)
                    if isinstance(item, dict)
                    else REDACTED
                )
            elif _secret_param(key) and not _plain_identifier_or_count(key, item):
                redacted[key] = REDACTED
            else:
                redacted[key] = redact_params(item)
        return redacted
    if isinstance(value, list):
        return [redact_params(item) for item in value]
    return value


def holds_redacted_value(value: object, *, secret: bool = False) -> bool:
    """Whether arguments send the filter text back where ``redact_params`` puts it.

    Under any other name the same text is ordinary data, such as a dataset cell
    copied from a scrubbed log.
    """
    if secret and isinstance(value, str) and REDACTED in value:
        # A model may write a map or a list as JSON text, which tools decode.
        try:
            value = json.loads(value)
        except ValueError:
            return value == REDACTED
    if isinstance(value, dict):
        return any(
            holds_redacted_value(item, secret=secret or is_redacted_param(key))
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(holds_redacted_value(item, secret=secret) for item in value)
    return secret and value == REDACTED


def _sanitize_params(params):
    """Serialize audit parameters without persisting credentials or env values."""
    if params is None:
        return {}
    return redact_params(json.loads(json.dumps(params, cls=_UUIDEncoder)))


def _file_text_tool_keys(tool_name: str) -> frozenset[str]:
    """The tool's own non-file argument names, from its input schema."""
    from mcp_server.generated_registry import registry

    tool = registry.get(tool_name)
    if tool is None:
        return frozenset()
    properties = tool.input_schema.get("properties") or {}
    return frozenset(name for name in properties if name != "files")


@lru_cache(maxsize=256)
def _compiled_property_validator(schema_json: str):
    """Compile and cache a Draft-7 validator for one tool argument schema.

    Returns ``None`` when the schema itself is malformed so subsequent calls
    fail closed without re-running ``check_schema`` on every audit record.
    """
    from jsonschema import Draft7Validator, FormatChecker
    from jsonschema.exceptions import SchemaError

    single = json.loads(schema_json)
    try:
        # check_schema turns a malformed keyword into SchemaError before any
        # value is evaluated.
        Draft7Validator.check_schema(single)
    except SchemaError:
        return None

    format_checker = FormatChecker()

    @format_checker.checks("uuid")
    def _check_uuid(value: object) -> bool:
        return not isinstance(value, str) or _is_uuid_string(value)

    return Draft7Validator(single, format_checker=format_checker)


def _schema_accepts(tool_name: str, key: str, value: object) -> bool:
    """Whether a value is valid for the tool's own schema of that argument."""
    from referencing.exceptions import Unresolvable

    from mcp_server.generated_registry import registry

    tool = registry.get(tool_name)
    if tool is None:
        return False
    schema = tool.input_schema
    prop = (schema.get("properties") or {}).get(key)
    if not isinstance(prop, dict):
        return False
    single = {
        "type": "object",
        "properties": {key: prop},
        "definitions": schema.get("definitions", {}),
    }
    try:
        schema_json = json.dumps(single, sort_keys=True, separators=(",", ":"))
    except TypeError:
        return False
    validator = _compiled_property_validator(schema_json)
    if validator is None:
        return False
    try:
        # A dangling $ref raises Unresolvable during validation; fail closed.
        return bool(validator.is_valid({key: value}))
    except Unresolvable:
        return False


def _without_secrets(text: str) -> str:
    """The text with each match of the skills checker's secret patterns redacted.

    Only known token shapes are caught: the checker also redacts secrets it found
    elsewhere in the files, which this does not see.
    """
    from model_hub.services.skills_hub.checks import _redact

    return _redact(text)


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _file_summary(item: object) -> object:
    """A file argument reduced to its path, size and sha256.

    Only a path the skills API accepts is kept, with known token shapes in it
    redacted.
    """
    from model_hub.services.skills_hub.checks import path_is_valid

    if not isinstance(item, dict):
        return REDACTED
    path = item.get("path")
    if isinstance(path, str) and path_is_valid(path):
        path = _without_secrets(path)
    else:
        path = REDACTED
    summary: dict[str, object] = {"path": path}
    content = item.get("content")
    if isinstance(content, str):
        data = content.encode("utf-8", "surrogatepass")
        summary["size_bytes"] = len(data)
        summary["sha256"] = hashlib.sha256(data).hexdigest()
    elif content is None:
        # A file sent by reference carries its hash and may carry its size;
        # keep only well-formed values, never a caller-forged string. Keeping
        # the size also leaves an already-scrubbed record unchanged.
        size_bytes = item.get("size_bytes")
        if (
            isinstance(size_bytes, int)
            and not isinstance(size_bytes, bool)
            and size_bytes >= 0
        ):
            summary["size_bytes"] = size_bytes
        digest = item.get("sha256")
        if isinstance(digest, str) and _SHA256_HEX.fullmatch(digest.lower()):
            summary["sha256"] = digest.lower()
    return summary


def _file_summaries(files: object) -> object:
    """A summary of each file, for at most as many files as one publish may
    carry; past that, one REDACTED entry stands for the rest."""
    from model_hub.services.skills_hub.limits import MAX_FILES

    if not isinstance(files, list):
        return REDACTED
    summaries = [_file_summary(item) for item in files[:MAX_FILES]]
    if len(files) > MAX_FILES:
        summaries.append(REDACTED)
    return summaries


def _keep_file_digests_only(tool_name: str, params: object) -> object:
    """Drop the text of the files a publishing tool was called with.

    The usage record is an audit log, not a copy of the skill. Text that a
    secret warning flagged would otherwise be stored verbatim. Dry runs send the
    same files, so they are covered too. Neither transport validates the
    arguments before recording, so only the tool's own argument names keep
    their values, and only when the value fits that argument's schema (``note``
    is free text, kept as sent up to MAX_KEPT_CHARS); any other value is
    stored as REDACTED. A name the tool does not define is not stored at all,
    only counted under FILTERED_NAMES_KEY. Each file keeps its path (only a
    valid one, and redacted, as in _file_summary), size and sha256.
    """
    if tool_name not in FILE_TEXT_TOOLS:
        return params
    if not isinstance(params, dict):
        return params if not params else REDACTED
    allowed = _file_text_tool_keys(tool_name)
    kept: dict[object, object] = {}
    filtered_names = 0
    for key, value in params.items():
        if key == "files":
            kept[key] = _file_summaries(value)
        elif key in allowed:
            kept[key] = value if _schema_accepts(tool_name, key, value) else REDACTED
        else:
            filtered_names += 1
    if filtered_names:
        kept[FILTERED_NAMES_KEY] = filtered_names
    return kept


def _summary(value: object) -> object:
    """What a usage record keeps of a text or of a list or map of texts."""
    if value is None or isinstance(value, bool) or value == REDACTED:
        return value
    if isinstance(value, str):
        kind, text = "string", value
    else:
        kinds: dict[type, str] = {list: "list", dict: "object"}
        kind = kinds.get(type(value), "number")
        text = json.dumps(value, sort_keys=True)
    data = text.encode("utf-8", "surrogatepass")
    summary: dict[str, object] = {"type": kind}
    if isinstance(value, str | list | dict):
        summary["count"] = len(value)
    summary["size_bytes"] = len(data)
    summary["sha256"] = hashlib.sha256(data).hexdigest()
    return summary


def _nested_schemas(schema: object, definitions: dict, seen: frozenset = frozenset()):
    """Each (name, schema) of the properties below ``schema``, at any depth."""
    if not isinstance(schema, dict):
        return
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref not in seen:
        target = definitions.get(ref.rsplit("/", 1)[-1])
        yield from _nested_schemas(target, definitions, seen | {ref})
    for branch in ("anyOf", "oneOf", "allOf"):
        for part in schema.get(branch) or ():
            yield from _nested_schemas(part, definitions, seen)
    yield from _nested_schemas(schema.get("items"), definitions, seen)
    for name, child in (schema.get("properties") or {}).items():
        yield name, child
        yield from _nested_schemas(child, definitions, seen)


def _takes_text(schema: object) -> bool:
    """Whether a property is itself a string or a list of strings."""
    if not isinstance(schema, dict):
        return False
    if schema.get("type") == "string":
        return True
    return any(
        _takes_text(part)
        for part in (
            schema.get("items"),
            *(schema.get("anyOf") or ()),
            *(schema.get("oneOf") or ()),
            *(schema.get("allOf") or ()),
        )
    )


@lru_cache(maxsize=512)
def _text_rules(
    tool_name: str,
) -> tuple[frozenset[str], dict[str, frozenset[str]] | None, dict[str, frozenset[str]]]:
    """The content names of a tool, its arguments with their enums, and its mixed
    arguments.

    A mixed argument holds content beside settings, such as the messages and the
    model of a prompt. Only the strings under the names it defines are kept, so a
    text sent under a wrong name or in the wrong place is not stored either.
    """
    from mcp_server.generated_registry import registry

    content = CONTENT_KEYS | TOOL_CONTENT_KEYS.get(tool_name, frozenset())
    tool = registry.get(tool_name)
    if tool is None:
        return content, None, {}
    definitions = tool.input_schema.get("definitions") or {}
    properties = tool.input_schema.get("properties") or {}
    mixed = {}
    for argument, schema in properties.items():
        nested = list(_nested_schemas(schema, definitions))
        if any(name in content for name, _ in nested):
            mixed[argument] = frozenset(
                name for name, child in nested if _takes_text(child)
            )
    arguments = {
        name: frozenset(
            value for value in schema.get("enum") or () if isinstance(value, str)
        )
        for name, schema in properties.items()
    }
    return content, arguments, mixed


def _keep_no_texts(tool_name: str, params: object) -> tuple[object, bool]:
    """``params`` with every text replaced by its summary, and whether any was.

    IDs, names, enums, numbers and filters stay as they are.
    """
    content, arguments, mixed = _text_rules(tool_name)
    replaced = False

    def summarize(value: object) -> object:
        nonlocal replaced
        summary = _summary(value)
        replaced = replaced or summary is not value
        return summary

    def visit(value: object, name: str, readable: frozenset[str] | None) -> object:
        """``readable``: the only names whose strings are kept; None for all."""
        nonlocal replaced
        if isinstance(value, dict):
            kept = {}
            for key, item in value.items():
                if len(key) > _MAX_KEPT_NAME_CHARS:
                    replaced = True
                    digest = hashlib.sha256(key.encode("utf-8", "surrogatepass"))
                    label = f"[{len(key)} characters, sha256 {digest.hexdigest()}]"
                else:
                    label = key
                kept[label] = (
                    summarize(item) if key in content else visit(item, key, readable)
                )
            return kept
        if isinstance(value, list):
            return [visit(item, name, readable) for item in value]
        if not isinstance(value, str) or value == REDACTED:
            return value
        if len(value) > MAX_KEPT_CHARS:
            return summarize(value)
        if readable is not None and name not in readable and not _is_uuid_string(value):
            return summarize(value)
        if value.lstrip()[:1] in ("{", "["):
            # Some clients send a map or a list as JSON text.
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                return summarize(value)
            before, replaced = replaced, False
            visit(decoded, name, readable)
            holds_text, replaced = replaced, before
            if holds_text or redact_params(decoded) != decoded:
                return summarize(value)
        return value

    if not isinstance(params, dict):
        return visit(params, "", None), replaced
    kept: dict[str, object] = {}
    for key, value in params.items():
        if key == "files" and tool_name in FILE_TEXT_TOOLS:
            kept[key] = value  # Already paths, sizes and hashes only.
        elif (
            arguments is not None and key not in arguments and key != FILTERED_NAMES_KEY
        ):
            # Not an argument of this tool: a wrong name can hold any text.
            kept.update(visit({key: value}, key, frozenset()))  # type: ignore[call-overload]
        elif arguments and isinstance(value, str) and value in arguments.get(key, ()):
            # One of the fixed choices, also under a name that is content elsewhere.
            kept[key] = value
        else:
            kept.update(visit({key: value}, key, mixed.get(key)))  # type: ignore[call-overload]
    return kept, replaced


_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def _error_without_texts(error_msg: str, error_code: str, params: object) -> str:
    """An error of a call whose texts are not stored: it can quote them."""
    if error_msg.startswith(ARGUMENT_ERROR_PREFIX):
        return "Tool call failed; invalid arguments omitted from audit log."
    if error_msg == UNEXPECTED_ERROR:
        return error_msg
    message = "Tool call failed; details omitted from audit log: they can quote the text of the call."
    if _ERROR_CODE.fullmatch(error_code) and error_code not in json.dumps(
        params, cls=_UUIDEncoder
    ):
        message += f" Code: {error_code}."
    return message


def scrub_publish_skill_usage_records(
    *, using: str = "default", batch_size: int = 500
) -> int:
    """Idempotently scrub raw file contents/invalid-arg leaks from legacy publish_skill MCPUsageRecords."""
    from django.db import transaction

    scrubbed = 0
    last_id: uuid.UUID | None = None
    while True:
        qs = MCPUsageRecord._base_manager.using(using).filter(
            tool_name__in=SCRUBBED_TOOLS,
        )
        if last_id is not None:
            qs = qs.filter(id__gt=last_id)
        batch = list(qs.order_by("id")[:batch_size])
        if not batch:
            break
        last_id = batch[-1].id
        to_update = []
        for row in batch:
            sanitized = _keep_file_digests_only(
                row.tool_name, _sanitize_params(row.request_params)
            )
            err = row.error_message
            if (
                err
                and row.tool_name in SCRUBBED_TOOLS
                and err.startswith(ARGUMENT_ERROR_PREFIX)
            ):
                err = "Tool call failed; invalid arguments omitted from audit log."
            if sanitized != row.request_params or err != row.error_message:
                row.request_params = sanitized
                row.error_message = err
                to_update.append(row)
        if to_update:
            with transaction.atomic(using=using):
                MCPUsageRecord._base_manager.using(using).bulk_update(
                    to_update,
                    ["request_params", "error_message"],
                    batch_size=batch_size,
                )
            scrubbed += len(to_update)
        if len(batch) < batch_size:
            break
    return scrubbed


def record_usage(
    session,
    tool_name,
    tool_group,
    params,
    status,
    error_msg,
    latency_ms,
    *,
    error_code="",
):
    """Record a tool call in MCPUsageRecord, without the texts it carried."""
    sanitized = _sanitize_params(params)
    checked = _keep_file_digests_only(tool_name, sanitized)
    stored, texts_left_out = _keep_no_texts(tool_name, checked)
    if tool_name in FILE_TEXT_TOOLS and checked != sanitized:
        # An attempt's refusal can quote its files. A publishing one names the
        # finding only, but it can quote any other value that was left out.
        texts_left_out = (
            texts_left_out
            or tool_name not in SCRUBBED_TOOLS
            or not isinstance(checked, dict)
            or {**checked, "files": None} != {**sanitized, "files": None}
        )
    # API/provider errors can echo input credentials. Keep these error details
    # in the caller's response, not the persistent analytics record.
    if error_msg and sanitized != json.loads(
        json.dumps(params or {}, cls=_UUIDEncoder)
    ):
        error_msg = (
            "Tool call failed; credential-bearing details omitted from audit log."
        )
    elif (
        error_msg
        and tool_name in FILE_TEXT_TOOLS
        and error_msg.startswith(ARGUMENT_ERROR_PREFIX)
    ):
        # Argument validation quotes the offending value, here a file's text.
        error_msg = "Tool call failed; invalid arguments omitted from audit log."
    elif error_msg and texts_left_out and status != "rate_limited":
        error_msg = _error_without_texts(error_msg, error_code, params)
    # Calls to the platform's own MCP server are not metered. The BYO MCP
    # meter covers only customer-owned servers proxied through the gateway,
    # so this audit row is the only record a platform call leaves.
    MCPUsageRecord.objects.create(
        session=session,
        organization=session.organization,
        workspace=session.workspace,
        user=session.user,
        tool_name=tool_name,
        tool_group=tool_group,
        request_params=stored,
        response_status=status,
        error_message=error_msg,
        latency_ms=latency_ms,
    )


def update_session_counters(session, is_error: bool):
    """Update session tool_call_count and error_count."""
    from django.db.models import F
    from django.utils import timezone

    MCPSession.objects.filter(pk=session.pk).update(
        tool_call_count=F("tool_call_count") + 1,
        error_count=F("error_count") + int(is_error),
        last_activity_at=timezone.now(),
    )
