"""Usage is filed under a workspace only when its event names one, so every place
that builds a usage event puts ``workspace_id`` in its properties or says here why
it cannot."""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SKIPPED_DIRS = {"tests", "migrations", "cloud", ".venv", "node_modules"}
KEY = "workspace_id"

INGEST = "ingested data, metered by organization"
ALLOWED = {
    ("agentcc/services/log_ingestion.py", "emit_gateway_log_bytes"): "org-wide batch",
    ("agentcc/services/log_ingestion.py", "_meter_requests"): "org-wide batch",
    ("ee/jev/metering.py", "build_usage_events"): "named by its callers",
    ("model_hub/views/datasets/create/file_upload.py", "upload_file_to_minio"): INGEST,
    (
        "tfc/temporal/simulate/activities.py",
        "generate_synthetic_data_activity",
    ): "nothing starts it",
    (
        "tfc/temporal/simulate/activities.py",
        "generate_column_data_activity",
    ): "nothing starts it",
    ("tfc/utils/storage.py", "upload_document_to_s3"): INGEST,
    ("tfc/utils/storage.py", "upload_image_to_s3"): INGEST,
    ("tfc/utils/storage.py", "upload_audio_to_s3_duration"): INGEST,
    ("tfc/utils/storage.py", "upload_audio_to_s3"): INGEST,
    ("tfc/utils/storage.py", "upload_video_to_s3"): INGEST,
    ("tracer/tasks/dataset.py", "_emit_dataset_storage_usage"): "not billed",
    ("tracer/utils/usage_emit.py", "emit_span_ingestion_usage"): INGEST,
}


def _called(call):
    return getattr(call.func, "id", getattr(call.func, "attr", None))


def _is_key(node):
    return isinstance(node, ast.Constant) and node.value == KEY


def _written_to(name, function):
    """What the function puts in the dict ``name``: (value, whether by that key)."""
    for node in ast.walk(function):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == name:
                    yield node.value, False
                elif (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == name
                ):
                    yield None, _is_key(target.slice)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
        ):
            if node.func.attr == "update":
                for value in node.args:
                    yield value, False
                yield None, any(word.arg == KEY for word in node.keywords)
            elif node.func.attr == "setdefault" and node.args:
                yield None, _is_key(node.args[0])


def _holds_key(value, function, seen=frozenset()):
    """Whether the dict that ``value`` builds has the key. It follows dicts only: a
    workspace given to something else in the function does not count."""
    if isinstance(value, ast.Dict):
        return any(
            _is_key(key)
            or (
                # ``**other``, or the ``properties`` of ``UsageEvent(**fields)``.
                (key is None or getattr(key, "value", None) == "properties")
                and _holds_key(item, function, seen)
            )
            for key, item in zip(value.keys, value.values, strict=True)
        )
    if isinstance(value, ast.Name) and value.id not in seen:
        return any(
            by_key or _holds_key(item, function, seen | {value.id})
            for item, by_key in _written_to(value.id, function)
        )
    if isinstance(value, ast.Call):
        return (
            _called(value) == "dict" and any(word.arg == KEY for word in value.keywords)
        ) or any(_holds_key(item, function, seen) for item in value.args)
    if isinstance(value, ast.IfExp):
        return _holds_key(value.body, function, seen) and _holds_key(
            value.orelse, function, seen
        )
    return False


def _in_node(name, node, outer):
    for child in ast.iter_child_nodes(node):
        function = outer
        if outer is None and isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            function = child
        if isinstance(child, ast.Call) and _called(child) == "UsageEvent":
            named = function is not None and any(
                _holds_key(word.value, function)
                for word in child.keywords
                if word.arg in ("properties", None)
            )
            yield name, getattr(function, "name", ""), named
        yield from _in_node(name, child, function)


def _emitters():
    """(file, outermost function, whether it names the workspace) per event."""
    for path in sorted(ROOT.rglob("*.py")):
        if SKIPPED_DIRS & set(path.relative_to(ROOT).parts):
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        if path.name == "conftest.py" or "UsageEvent(" not in source:
            continue
        yield from _in_node(path.relative_to(ROOT).as_posix(), ast.parse(source), None)


def _unnamed():
    return {(name, function) for name, function, named in _emitters() if not named}


def test_every_usage_event_names_its_workspace():
    assert _unnamed() - ALLOWED.keys() == set()


def test_the_allowlist_holds_no_site_that_is_fixed_or_gone():
    present = {key for key in ALLOWED if (ROOT / key[0]).exists()}
    assert present - _unnamed() == set()
