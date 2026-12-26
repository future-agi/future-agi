"""Guard: storage calls on the upload bucket stay off private-prefix keys.

Objects under ``PRIVATE_PREFIXES`` are written to the private bucket through
``tfc.utils.private_storage``. A reader, cleaner or eraser that goes straight to
``UPLOAD_BUCKET_NAME`` misses every object written since, so new code must go
through the facade. This test lists every direct storage call whose bucket is
the upload bucket and fails on any call site that is not reviewed below.

To add a site: route private-prefix keys through ``tfc.utils.private_storage``
(or gate the upload-bucket call on ``not key.startswith(PRIVATE_PREFIXES)``),
then list it here with the reason the upload bucket is right for it.
"""

from __future__ import annotations

import ast
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]

STORAGE_OPERATIONS = frozenset(
    {
        "compose_object",
        "copy_object",
        "fget_object",
        "fput_object",
        "get_object",
        "get_presigned_object_url",
        "list_objects",
        "presigned_get_object",
        "put_object",
        "remove_object",
        "remove_objects",
        "stat_object",
    }
)

_PRIVATE_KEYS_ROUTED = (
    "private-prefix keys go through tfc.utils.private_storage; only other keys "
    "reach the upload bucket"
)
_COMPARE = "compare/ stays in the upload bucket: its writer, reader and cleanup"
_RECORDINGS = "call recordings stay in the upload bucket"
_USER_MEDIA = "dataset and user media under upload key prefixes, never private"
_BY_URL = "reads an object by its upload-bucket URL; private objects get no such URL"

# (path under futureagi/, enclosing function, storage operation) -> reason
REVIEWED_UPLOAD_BUCKET_CALLS: dict[tuple[str, str, str], str] = {
    (
        "ee/agenthub/insights/evidence.py",
        "_default_own_storage_reader",
        "get_object",
    ): _BY_URL,
    (
        "ee/agenthub/insights/evidence.py",
        "_default_own_storage_reader.read",
        "get_object",
    ): _BY_URL,
    (
        "model_hub/utils/compare_cleanup.py",
        "_expired_remote_compare_ids",
        "list_objects",
    ): _COMPARE,
    (
        "model_hub/views/datasets/create/file_upload.py",
        "download_file_from_minio",
        "fget_object",
    ): _USER_MEDIA,
    (
        "model_hub/views/datasets/create/file_upload.py",
        "upload_file_to_minio",
        "put_object",
    ): _USER_MEDIA,
    (
        "simulate/services/alk_simulate_ingestion.py",
        "store_alk_recording",
        "put_object",
    ): _RECORDINGS,
    (
        "simulate/services/call_evidence.py",
        "stored_artifact",
        "get_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/services/harness_readiness/evidence.py",
        "_read_trace",
        "get_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/services/hosted_harness_ingestion.py",
        "_artifact_object_exists",
        "stat_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/services/hosted_harness_ingestion.py",
        "_get_artifact_object",
        "get_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/services/hosted_harness_ingestion.py",
        "_put_artifact_object",
        "put_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/services/hosted_harness_ingestion.py",
        "_remove_artifact_object",
        "remove_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/services/run_export.py",
        "_read_call_rlds_steps",
        "get_object",
    ): _PRIVATE_KEYS_ROUTED,
    (
        "simulate/temporal/utils/async_storage.py",
        "_existing_rehosted_audio",
        "stat_object",
    ): _RECORDINGS,
    (
        "tfc/temporal/backfill/minimal_backfill.py",
        "_stored",
        "stat_object",
    ): _RECORDINGS,
    ("tfc/utils/storage.py", "delete_compare_folder", "list_objects"): _COMPARE,
    ("tfc/utils/storage.py", "delete_compare_folder", "remove_object"): _COMPARE,
    ("tfc/utils/storage.py", "download_json_from_s3", "get_object"): _COMPARE,
    ("tfc/utils/storage.py", "upload_compare_json_to_s3", "put_object"): _COMPARE,
    ("tfc/utils/storage.py", "upload_audio_to_s3", "put_object"): _USER_MEDIA,
    ("tfc/utils/storage.py", "upload_audio_to_s3_duration", "put_object"): _USER_MEDIA,
    ("tfc/utils/storage.py", "upload_document_to_s3", "put_object"): _USER_MEDIA,
    ("tfc/utils/storage.py", "upload_image_to_s3", "put_object"): _USER_MEDIA,
    ("tfc/utils/storage.py", "upload_stream_to_s3", "put_object"): _RECORDINGS,
    ("tfc/utils/storage.py", "upload_video_to_s3", "put_object"): _USER_MEDIA,
}


def _names_upload_bucket(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in {
            "UPLOAD_BUCKET_NAME",
            "upload_bucket_name",
        }:
            return True
        if isinstance(child, ast.Attribute) and child.attr == "UPLOAD_BUCKET_NAME":
            return True
        if isinstance(child, ast.Constant) and child.value == "UPLOAD_BUCKET_NAME":
            return True
    return False


def _upload_bucket_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Local names bound to the upload bucket: assignments and defaults."""
    names: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and _names_upload_bucket(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.target, ast.Name)
            and _names_upload_bucket(node.value)
        ):
            names.add(node.target.id)
    positional = function.args.posonlyargs + function.args.args
    for default, arg in zip(
        reversed(function.args.defaults), reversed(positional), strict=False
    ):
        if _names_upload_bucket(default):
            names.add(arg.arg)
    for default, arg in zip(
        function.args.kw_defaults, function.args.kwonlyargs, strict=True
    ):
        if default is not None and _names_upload_bucket(default):
            names.add(arg.arg)
    return names


def _bucket_argument(call: ast.Call) -> ast.AST | None:
    if call.args:
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg == "bucket_name":
            return keyword.value
    return None


def _upload_bucket_calls(
    path: str, function: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str
) -> set[tuple[str, str, str]]:
    bound = _upload_bucket_names(function)
    found: set[tuple[str, str, str]] = set()
    for node in ast.walk(function):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in STORAGE_OPERATIONS
        ):
            continue
        bucket = _bucket_argument(node)
        if bucket is None:
            continue
        if _names_upload_bucket(bucket) or (
            isinstance(bucket, ast.Name) and bucket.id in bound
        ):
            found.add((path, qualname, node.func.attr))
    return found


# The facade itself reads the upload bucket for the legacy fallback.
FACADE_MODULE = Path("tfc/utils/private_storage.py")


def _is_production_module(relative: Path) -> bool:
    parts = relative.parts
    return not (
        relative == FACADE_MODULE
        # Virtualenvs, caches and other tool directories.
        or any(part.startswith(".") or part == "node_modules" for part in parts)
        # The private enterprise overlay is checked out here only in some builds.
        or parts[:2] == ("ee", "cloud")
        or "tests" in parts
        or "migrations" in parts
        or relative.name.startswith("test_")
        or relative.name == "conftest.py"
    )


def _module_upload_bucket_calls(
    path: str, node: ast.AST, prefix: str
) -> set[tuple[str, str, str]]:
    """Upload-bucket storage calls in every function under ``node``, by qualname."""
    found: set[tuple[str, str, str]] = set()
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            qualname = prefix + child.name
            found.update(_upload_bucket_calls(path, child, qualname))
            found.update(_module_upload_bucket_calls(path, child, qualname + "."))
        elif isinstance(child, ast.ClassDef):
            found.update(
                _module_upload_bucket_calls(path, child, prefix + child.name + ".")
            )
    return found


def upload_bucket_call_sites(root: Path = BACKEND_ROOT) -> set[tuple[str, str, str]]:
    sites: set[tuple[str, str, str]] = set()
    for source in sorted(root.rglob("*.py")):
        relative = source.relative_to(root)
        if not _is_production_module(relative):
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        path = relative.as_posix()
        sites.update(_module_upload_bucket_calls(path, tree, ""))
    return sites


def test_every_upload_bucket_storage_call_is_reviewed():
    unreviewed = sorted(
        upload_bucket_call_sites() - set(REVIEWED_UPLOAD_BUCKET_CALLS),
    )
    assert not unreviewed, (
        "Storage calls on UPLOAD_BUCKET_NAME outside the private-storage facade. "
        "Route private-prefix keys through tfc.utils.private_storage, then add "
        "the call site to REVIEWED_UPLOAD_BUCKET_CALLS with its reason: "
        f"{unreviewed}"
    )


def test_guard_flags_a_direct_private_prefix_read(tmp_path):
    module = tmp_path / "simulate" / "services" / "new_reader.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        "from tfc.settings.settings import UPLOAD_BUCKET_NAME\n"
        "from tfc.utils.storage_client import get_storage_client\n"
        "\n"
        "def read_release(key):\n"
        "    return get_storage_client().get_object(UPLOAD_BUCKET_NAME, key)\n"
        "\n"
        "def erase(org_id):\n"
        "    bucket = getattr(settings, 'UPLOAD_BUCKET_NAME', None)\n"
        "    client = get_storage_client()\n"
        "    for obj in client.list_objects(bucket, prefix=f'harness-releases/{org_id}/'):\n"
        "        client.remove_object(bucket_name=bucket, object_name=obj.object_name)\n"
        "\n"
        "def read_private(key):\n"
        "    from tfc.utils.private_storage import get_private_object\n"
        "    return get_private_object(key)\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "simulate" / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_new_reader.py").write_text(
        "def test_x(client):\n    client.get_object(UPLOAD_BUCKET_NAME, 'k')\n",
        encoding="utf-8",
    )

    assert upload_bucket_call_sites(tmp_path) == {
        ("simulate/services/new_reader.py", "read_release", "get_object"),
        ("simulate/services/new_reader.py", "erase", "list_objects"),
        ("simulate/services/new_reader.py", "erase", "remove_object"),
    }
