"""The root Docker Compose files must pass PRIVATE_STORAGE_BUCKET through empty.

A non-empty Compose default such as ``${PRIVATE_STORAGE_BUCKET:-futureagi-private}``
applies to every storage backend, overriding external S3/GCS installs (which then
attempt ``s3:CreateBucket`` on a globally scoped bucket name, or on GCS use a
bucket nobody created). Using ``${PRIVATE_STORAGE_BUCKET:-}`` leaves it unset
when unconfigured (so bundled MinIO still defaults to ``futureagi-private`` in
``tfc.utils.private_storage`` while external S3/GCS keep their own rules) and
still forwards an operator's root ``.env`` value into services without
``env_file`` such as ``postgres-schema-bootstrap``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    ROOT / "docker-compose.yml",
    ROOT / "docker-compose.distributed.yml",
)
PASSTHROUGH_VALUE = "${PRIVATE_STORAGE_BUCKET:-}"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def _environment(service: dict) -> dict[str, object]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(key): value for key, value in env.items()}
    result: dict[str, object] = {}
    for item in env:
        key, sep, value = str(item).partition("=")
        result[key] = value if sep else None
    return result


@pytest.mark.parametrize("compose_path", COMPOSE_FILES, ids=lambda p: p.name)
def test_root_compose_never_hardcodes_private_storage_bucket_default(
    compose_path: Path,
):
    doc = _load(compose_path)
    services = doc.get("services") or {}
    assert services, f"{compose_path.name} defines no services"
    for name, spec in services.items():
        env = _environment(spec or {})
        if "PRIVATE_STORAGE_BUCKET" in env:
            assert env["PRIVATE_STORAGE_BUCKET"] == PASSTHROUGH_VALUE, (
                f"{compose_path.name} service {name!r} sets PRIVATE_STORAGE_BUCKET="
                f"{env['PRIVATE_STORAGE_BUCKET']!r}; must be absent or "
                f"{PASSTHROUGH_VALUE!r} so external S3/GCS installs are not forced "
                "onto a bundled-MinIO bucket name"
            )


@pytest.mark.parametrize(
    ("filename", "service_names"),
    [
        ("docker-compose.yml", ("app",)),
        (
            "docker-compose.distributed.yml",
            ("backend", "worker-simulation-runner", "postgres-schema-bootstrap"),
        ),
    ],
)
def test_root_compose_forwards_private_storage_bucket_to_runtime_and_bootstrap_services(
    filename: str, service_names: tuple[str, ...]
):
    doc = _load(ROOT / filename)
    services = doc.get("services") or {}
    for service_name in service_names:
        assert service_name in services, f"{filename} missing service {service_name!r}"
        env = _environment(services[service_name] or {})
        assert env.get("PRIVATE_STORAGE_BUCKET") == PASSTHROUGH_VALUE, (
            f"{filename} service {service_name!r} must pass through "
            f"{PASSTHROUGH_VALUE!r} so operator-configured buckets reach services "
            "with and without env_file"
        )
