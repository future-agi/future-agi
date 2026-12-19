"""Notification filters: which gateway requests a webhook, an email alert or
an alert rule hears about (TH-15429).

A filter has three optional parts. ``api_keys`` lists gateway key ids (the
log's ``auth_key_id``, ``AgentccAPIKey.gateway_key_id``): the identity the
gateway has when it evaluates an alert rule, and one the platform resolves to
a key, so an id means the same key in both runtimes. The console's picker
stores ids and shows names. A key name also matches, so filters saved by name
before keep working, but a name is not unique in an organization and stops
matching when the key is renamed. ``metadata`` maps an ``x-agentcc-metadata`` key (``application``,
``service``, ``featureId`` ...) to the values that match; ``status_classes``
lists ``4xx``, ``5xx`` or ``provider``. A part that is absent or empty matches
every request. A request must match every part that is set, and any one value
within a part. Matching is exact and case-sensitive: ``Prod`` does not match
``prod``.

The status class narrows ``error.occurred`` only: a webhook that filters on
5xx still hears ``guardrail.triggered`` for the keys and metadata it names. The
gateway's alert rules read the same classes (``agentcc-gateway`` internal
alerting ``Filter``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from agentcc.models.request_log import RequestLogTag

STATUS_CLIENT = "4xx"
STATUS_SERVER = "5xx"
STATUS_PROVIDER = "provider"
STATUS_CLASSES = (STATUS_CLIENT, STATUS_SERVER, STATUS_PROVIDER)

ERROR_EVENT = "error.occurred"

MAX_VALUES = 50
MAX_VALUE_LENGTH = 256
MAX_METADATA_KEYS = 20
MAX_METADATA_KEY_LENGTH = 64

CLIENT_CANCELLED_STATUS_CODE = 499


class FilterError(ValueError):
    """A filter that may not be saved; the message says why."""


def _string_list(value, path: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise FilterError(f"{path} must be a list of strings.")
    if len(value) > MAX_VALUES:
        raise FilterError(f"{path} may hold at most {MAX_VALUES} values.")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise FilterError(f"{path} must be a list of strings.")
        item = item.strip()
        if not item:
            raise FilterError(f"{path} holds an empty value.")
        if len(item) > MAX_VALUE_LENGTH:
            raise FilterError(
                f"{path} holds a value longer than {MAX_VALUE_LENGTH} characters."
            )
        if any(ch in item for ch in "\x00\r\n"):
            raise FilterError(f"{path} holds a control character.")
        if item not in out:
            out.append(item)
    return out


def normalize_filters(value, path: str = "filters") -> dict:
    """The filter as it is stored, or FilterError.

    Values are trimmed and de-duplicated, and empty parts are dropped, so an
    empty dict is a filter that matches every request.
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise FilterError(f"{path} must be a JSON object.")
    unknown = set(value) - {"api_keys", "metadata", "status_classes"}
    if unknown:
        raise FilterError(
            f"{path} has unknown fields: {', '.join(sorted(map(str, unknown)))}. "
            "Use api_keys, metadata or status_classes."
        )
    out: dict = {}

    api_keys = _string_list(value.get("api_keys"), f"{path}.api_keys")
    if api_keys:
        out["api_keys"] = api_keys

    metadata = value.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            raise FilterError(f"{path}.metadata must be a JSON object.")
        if len(metadata) > MAX_METADATA_KEYS:
            raise FilterError(
                f"{path}.metadata may name at most {MAX_METADATA_KEYS} keys."
            )
        cleaned: dict[str, list[str]] = {}
        for key, values in metadata.items():
            name = key.strip() if isinstance(key, str) else ""
            if not name or len(name) > MAX_METADATA_KEY_LENGTH:
                raise FilterError(
                    f"{path}.metadata keys must be 1 to "
                    f"{MAX_METADATA_KEY_LENGTH} characters."
                )
            items = _string_list(values, f"{path}.metadata.{name}")
            if items:
                cleaned[name] = items
        if cleaned:
            out["metadata"] = cleaned

    classes = _string_list(value.get("status_classes"), f"{path}.status_classes")
    for item in classes:
        if item not in STATUS_CLASSES:
            raise FilterError(
                f"{path}.status_classes holds {item!r}. "
                f"Use {', '.join(STATUS_CLASSES)}."
            )
    if classes:
        out["status_classes"] = classes
    return out


def entry_metadata(entry: Mapping) -> dict:
    metadata = entry.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def entry_status_code(entry: Mapping) -> int:
    try:
        return int(entry.get("status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


def entry_is_error(entry: Mapping) -> bool:
    """Whether a log entry is a failed request. A client cancellation (499) is not."""
    status = entry_status_code(entry)
    if status == CLIENT_CANCELLED_STATUS_CODE:
        return False
    return bool(entry.get("is_error", False)) or status >= 400


def status_class(entry: Mapping) -> str:
    """The class of a failed request: provider, 4xx or 5xx; "" if it did not fail.

    A provider's own error (the log's error_source), or a provider that
    answered badly or not at all (its error_category), is provider whatever
    its status. A client cancellation (499) is not a failure.
    """
    if not entry_is_error(entry):
        return ""
    status = entry_status_code(entry)
    if (
        entry.get("error_source") == STATUS_PROVIDER
        or entry.get("error_category") == STATUS_PROVIDER
    ):
        return STATUS_PROVIDER
    if 400 <= status < 500:
        return STATUS_CLIENT
    return STATUS_SERVER


def _metadata_value(metadata: Mapping, key: str) -> str:
    value = metadata.get(key)
    if value is None:
        return ""
    return str(value).strip()


def matches(
    filters: Mapping | None,
    entry: Mapping,
    event_type: str,
    key_names: Iterable[str] = (),
) -> bool:
    """Whether a log entry's event passes the filter.

    ``key_names`` are the entry's gateway key id and, when the platform knows
    the key, its name.
    """
    if not filters:
        return True
    api_keys = filters.get("api_keys") or []
    if api_keys:
        names = {name for name in key_names if name}
        if not names.intersection(api_keys):
            return False
    metadata = entry_metadata(entry)
    for key, values in (filters.get("metadata") or {}).items():
        if values and _metadata_value(metadata, key) not in values:
            return False
    classes = filters.get("status_classes") or []
    if classes and event_type == ERROR_EVENT and status_class(entry) not in classes:
        return False
    return True


def route_fields(
    entry: Mapping,
    filters: Mapping | None,
    key_id: str,
    key_name: str,
) -> dict:
    """What a notification payload says about whose request it was.

    The key, the application and service metadata, the status class and, under
    ``metadata``, each metadata key the filter names (featureId, for one).
    """
    metadata = entry_metadata(entry)
    application = _metadata_value(metadata, RequestLogTag.APPLICATION.value)
    service = _metadata_value(metadata, RequestLogTag.SERVICE.value)
    routed = {}
    for key in (filters or {}).get("metadata") or {}:
        value = _metadata_value(metadata, key)
        if value:
            routed[key] = value
    if application:
        routed.setdefault(RequestLogTag.APPLICATION.value, application)
    if service:
        routed.setdefault(RequestLogTag.SERVICE.value, service)
    return {
        "api_key_id": key_id or "",
        "api_key_name": key_name or "",
        "application": application,
        "service": service,
        "status_class": status_class(entry),
        "error_code": str(entry.get("error_code") or ""),
        "metadata": routed,
    }
