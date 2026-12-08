"""Apply the file evidence contract before OTLP requests enter durable queues."""

from tracer.utils.skill_files_read import (
    DROPPED_COUNT_KEY,
    MAX_COUNT,
    MAX_ENTRIES,
    MAX_ORDINAL,
    ORDINAL_KEY,
    UNMANAGED_COUNT_KEY,
    reserved,
)


def _wire_int(value, maximum):
    if not isinstance(value, dict) or len(value) != 1:
        return False
    raw = value.get("int_value", value.get("intValue"))
    if isinstance(raw, str) and len(raw) <= 19 and raw.isascii() and raw.isdecimal():
        raw = int(raw)
    return type(raw) is int and 0 <= raw <= maximum


def _keep_json(item, span):
    key = item.get("key")
    if not reserved(key):
        return True
    if not span or set(item) != {"key", "value"}:
        return False
    value = item["value"]
    if key in (DROPPED_COUNT_KEY, UNMANAGED_COUNT_KEY):
        return _wire_int(value, MAX_COUNT)
    if key != ORDINAL_KEY or not isinstance(value, dict) or len(value) != 1:
        return False
    array = value.get("array_value", value.get("arrayValue"))
    if not isinstance(array, dict) or array.keys() - {"values"}:
        return False
    items = array.get("values", [])
    return (
        isinstance(items, list)
        and len(items) <= MAX_ENTRIES
        and all(_wire_int(v, MAX_ORDINAL) for v in items)
    )


def _clean_owner(owner, *, span=False):
    if "attributes" in owner:
        owner["attributes"] = [a for a in owner["attributes"] if _keep_json(a, span)]


def sanitize_otlp_json(request):
    for resource_field in ("resource_spans", "resourceSpans"):
        for resource in request.get(resource_field, []):
            _clean_owner(resource.get("resource", {}))
            for scope_field in ("scope_spans", "scopeSpans"):
                for scope in resource.get(scope_field, []):
                    _clean_owner(scope.get("scope", {}))
                    for span in scope.get("spans", []):
                        _clean_owner(span, span=True)
                        for field in ("events", "links"):
                            for child in span.get(field, []):
                                _clean_owner(child)
    return request


def _keep_proto(item):
    key, value = item.key, item.value
    if key in (DROPPED_COUNT_KEY, UNMANAGED_COUNT_KEY):
        return value.HasField("int_value") and 0 <= value.int_value <= MAX_COUNT
    if key != ORDINAL_KEY or not value.HasField("array_value"):
        return False
    items = value.array_value.values
    return len(items) <= MAX_ENTRIES and all(
        v.HasField("int_value") and 0 <= v.int_value <= MAX_ORDINAL for v in items
    )


def _clean_proto(owner, *, span=False):
    for i in reversed(range(len(owner.attributes))):
        item = owner.attributes[i]
        if reserved(item.key):
            if span and _keep_proto(item):
                item.DiscardUnknownFields()
            else:
                del owner.attributes[i]


def sanitize_otlp_proto(request):
    for resource in request.resource_spans:
        _clean_proto(resource.resource)
        for scope in resource.scope_spans:
            _clean_proto(scope.scope)
            for span in scope.spans:
                _clean_proto(span, span=True)
                for event in span.events:
                    _clean_proto(event)
                for link in span.links:
                    _clean_proto(link)
