"""Unit tests for content-digest snapshot caching of Daytona Dockerfile builds."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

_FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]
if str(_FUTUREAGI_ROOT) not in sys.path:
    sys.path.insert(0, str(_FUTUREAGI_ROOT))


def _ensure_django_configured() -> None:
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                }
            }
        )


_ensure_django_configured()

from django.conf import settings  # noqa: E402
from django.core.cache import cache  # noqa: E402

from simulate.services.hosted_sandbox.base import SandboxLaunchSpec  # noqa: E402
from simulate.services.hosted_sandbox.daytona import (  # noqa: E402
    DaytonaSandboxRuntimeProvider,
    _dockerfile_snapshot_name,
)


def _spec(
    *, cpu: int = 2, memory_mb: int = 4096, disk_gb: int = 10
) -> SandboxLaunchSpec:
    return SandboxLaunchSpec(
        cpu_units=cpu,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        ttl_seconds=600,
        os_user="runner",
        labels={"run": "r1"},
        allowed_domains=("api.example.com",),
    )


def _install_fake_daytona(
    monkeypatch: pytest.MonkeyPatch,
    *,
    existing_snapshots: set[str] | None = None,
    snapshot_state: str = "active",
    conflict_on_create: bool = False,
    evict_on_sandbox_create: bool = False,
    with_snapshot_api: bool = True,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "existing": set(existing_snapshots or ()),
        "snapshot_get_calls": [],
        "snapshot_create_calls": [],
        "sandbox_create_calls": [],
        "from_dockerfile_calls": [],
    }

    class DaytonaError(Exception):
        def __init__(self, msg: str = "", status_code: int | None = None) -> None:
            super().__init__(msg)
            self.status_code = status_code

    class DaytonaNotFoundError(DaytonaError):
        pass

    class DaytonaConflictError(DaytonaError):
        pass

    class DaytonaConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class Resources:
        def __init__(self, cpu: int, memory: int, disk: int) -> None:
            self.cpu = cpu
            self.memory = memory
            self.disk = disk

    class Image:
        @staticmethod
        def from_dockerfile(path: str) -> str:
            state["from_dockerfile_calls"].append(path)
            return f"img:{path}"

    class CreateSnapshotParams:
        def __init__(self, name: str, image: Any, resources: Any = None) -> None:
            self.name = name
            self.image = image
            self.resources = resources

    class CreateSandboxFromImageParams:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    class CreateSandboxFromSnapshotParams:
        def __init__(self, **kwargs: Any) -> None:
            self.snapshot: str = str(kwargs.get("snapshot", ""))
            self.__dict__.update(kwargs)

    class _SnapshotService:
        def get(self, name: str) -> Any:
            state["snapshot_get_calls"].append(name)
            if name not in state["existing"]:
                raise DaytonaNotFoundError(f"missing {name}", status_code=404)
            return types.SimpleNamespace(name=name, state=snapshot_state)

        def create(self, params: CreateSnapshotParams) -> Any:
            state["snapshot_create_calls"].append(params)
            if conflict_on_create:
                state["existing"].add(params.name)
                raise DaytonaConflictError(f"exists {params.name}", status_code=409)
            state["existing"].add(params.name)
            return types.SimpleNamespace(name=params.name, state=snapshot_state)

    class _FakeSandbox:
        def __init__(self, sid: str) -> None:
            self.id = sid
            self.fs = types.SimpleNamespace()
            self.process = types.SimpleNamespace()

    class Daytona:
        def __init__(self, _cfg: Any) -> None:
            if with_snapshot_api:
                self.snapshot = _SnapshotService()

        def create(self, params: Any, *, timeout: int) -> _FakeSandbox:
            state["sandbox_create_calls"].append((params, timeout))
            if (
                evict_on_sandbox_create
                and isinstance(params, CreateSandboxFromSnapshotParams)
                and params.snapshot in state["existing"]
            ):
                state["existing"].discard(params.snapshot)
                raise DaytonaNotFoundError(
                    f"evicted {params.snapshot}", status_code=404
                )
            return _FakeSandbox(f"sb-{len(state['sandbox_create_calls'])}")

    mod = types.ModuleType("daytona")
    mod.Daytona = Daytona  # type: ignore[attr-defined]
    mod.DaytonaConfig = DaytonaConfig  # type: ignore[attr-defined]
    mod.DaytonaError = DaytonaError  # type: ignore[attr-defined]
    mod.DaytonaNotFoundError = DaytonaNotFoundError  # type: ignore[attr-defined]
    mod.DaytonaConflictError = DaytonaConflictError  # type: ignore[attr-defined]
    mod.Resources = Resources  # type: ignore[attr-defined]
    mod.Image = Image  # type: ignore[attr-defined]
    mod.CreateSandboxFromImageParams = CreateSandboxFromImageParams  # type: ignore[attr-defined]
    mod.CreateSandboxFromSnapshotParams = CreateSandboxFromSnapshotParams  # type: ignore[attr-defined]
    if with_snapshot_api:
        mod.CreateSnapshotParams = CreateSnapshotParams  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "daytona", mod)
    monkeypatch.setattr(settings, "DAYTONA_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(settings, "ALK_DAYTONA_SNAPSHOT", "", raising=False)
    monkeypatch.setattr(settings, "ALK_DAYTONA_SNAPSHOT_DIGEST", "", raising=False)
    return state


def test_dockerfile_builds_snapshot_once_and_reuses_across_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated creates with the same Dockerfile content build one snapshot and reuse it."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text("FROM python:3.12-slim\nRUN echo hi\n", encoding="utf-8")
    state = _install_fake_daytona(monkeypatch)
    monkeypatch.setattr(settings, "ALK_DAYTONA_DOCKERFILE", str(df), raising=False)

    expected_name = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)
    assert expected_name is not None

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)
    provider.create(_spec(), timeout=provider.create_timeout_seconds)

    assert len(state["snapshot_create_calls"]) == 1
    assert state["snapshot_create_calls"][0].name == expected_name
    assert len(state["from_dockerfile_calls"]) == 1
    assert len(state["sandbox_create_calls"]) == 2
    for params, _timeout in state["sandbox_create_calls"]:
        assert getattr(params, "snapshot", None) == expected_name


def test_dockerfile_content_change_derives_distinct_snapshot_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing Dockerfile bytes produces a new content-digest snapshot name."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text("FROM python:3.12-slim\nRUN echo v1\n", encoding="utf-8")
    name_v1 = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)

    df.write_text("FROM python:3.12-slim\nRUN echo v2\n", encoding="utf-8")
    name_v2 = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)

    name_v2_bigger = _dockerfile_snapshot_name(str(df), cpu=4, memory_gb=8, disk_gb=10)
    assert name_v1 != name_v2
    assert name_v2 != name_v2_bigger


def test_existing_snapshot_or_concurrent_conflict_reuses_without_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-existing snapshots and 409 conflicts on concurrent snapshot creation reuse cleanly."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text("FROM python:3.12-slim\nRUN echo race\n", encoding="utf-8")
    expected_name = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)
    assert expected_name is not None

    # 1. Pre-existing snapshot: never calls from_dockerfile or snapshot.create
    state_existing = _install_fake_daytona(
        monkeypatch, existing_snapshots={expected_name}
    )
    monkeypatch.setattr(settings, "ALK_DAYTONA_DOCKERFILE", str(df), raising=False)
    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)
    assert state_existing["snapshot_create_calls"] == []
    assert state_existing["from_dockerfile_calls"] == []
    assert state_existing["sandbox_create_calls"][0][0].snapshot == expected_name

    # 2. Concurrent conflict (409) on snapshot.create: proceeds with the snapshot name
    cache.clear()
    state_conflict = _install_fake_daytona(monkeypatch, conflict_on_create=True)
    provider2 = DaytonaSandboxRuntimeProvider()
    provider2.create(_spec(), timeout=provider2.create_timeout_seconds)
    assert len(state_conflict["snapshot_create_calls"]) == 1
    assert state_conflict["sandbox_create_calls"][0][0].snapshot == expected_name


def test_evicted_cached_snapshot_invalidates_and_falls_back_to_dockerfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a cached snapshot is deleted externally, create invalidates cache and falls back."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text("FROM python:3.12-slim\nRUN echo evict\n", encoding="utf-8")
    expected_name = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)
    assert expected_name is not None

    state = _install_fake_daytona(
        monkeypatch,
        existing_snapshots={expected_name},
        evict_on_sandbox_create=True,
    )
    monkeypatch.setattr(settings, "ALK_DAYTONA_DOCKERFILE", str(df), raising=False)

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)

    assert len(state["sandbox_create_calls"]) == 2
    assert (
        getattr(state["sandbox_create_calls"][0][0], "snapshot", None) == expected_name
    )
    assert getattr(state["sandbox_create_calls"][1][0], "image", None) == f"img:{df}"


def test_missing_snapshot_sdk_falls_back_cleanly_to_direct_dockerfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Daytona SDK lacks snapshot APIs, create falls back to Image.from_dockerfile."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text("FROM python:3.12-slim\n", encoding="utf-8")
    state = _install_fake_daytona(monkeypatch, with_snapshot_api=False)
    monkeypatch.setattr(settings, "ALK_DAYTONA_DOCKERFILE", str(df), raising=False)

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)

    assert len(state["sandbox_create_calls"]) == 1
    assert getattr(state["sandbox_create_calls"][0][0], "image", None) == f"img:{df}"


@pytest.mark.parametrize("bad_state", ["failed", "building"])
def test_non_ready_existing_snapshot_falls_back_without_create_or_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_state: str
) -> None:
    """Existing failed/building snapshots fall back to direct Dockerfile without create or caching."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text(f"FROM python:3.12-slim\nRUN echo {bad_state}\n", encoding="utf-8")
    expected_name = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)
    assert expected_name is not None

    state = _install_fake_daytona(
        monkeypatch,
        existing_snapshots={expected_name},
        snapshot_state=bad_state,
    )
    monkeypatch.setattr(settings, "ALK_DAYTONA_DOCKERFILE", str(df), raising=False)

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)

    assert state["snapshot_create_calls"] == []
    assert cache.get(f"daytona:dockerfile_snapshot:{expected_name}") is None
    assert len(state["sandbox_create_calls"]) == 1
    assert getattr(state["sandbox_create_calls"][0][0], "image", None) == f"img:{df}"


@pytest.mark.parametrize("bad_state", ["failed", "building"])
def test_conflict_on_non_ready_snapshot_falls_back_without_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_state: str
) -> None:
    """409 conflict against a failed/building snapshot re-queries and falls back without caching."""
    cache.clear()
    df = tmp_path / "Dockerfile.hosted"
    df.write_text(
        f"FROM python:3.12-slim\nRUN echo conflict-{bad_state}\n", encoding="utf-8"
    )
    expected_name = _dockerfile_snapshot_name(str(df), cpu=2, memory_gb=4, disk_gb=10)
    assert expected_name is not None

    state = _install_fake_daytona(
        monkeypatch,
        conflict_on_create=True,
        snapshot_state=bad_state,
    )
    monkeypatch.setattr(settings, "ALK_DAYTONA_DOCKERFILE", str(df), raising=False)

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)

    assert len(state["snapshot_create_calls"]) == 1
    assert len(state["snapshot_get_calls"]) == 2
    assert cache.get(f"daytona:dockerfile_snapshot:{expected_name}") is None
    assert len(state["sandbox_create_calls"]) == 1
    assert getattr(state["sandbox_create_calls"][0][0], "image", None) == f"img:{df}"
