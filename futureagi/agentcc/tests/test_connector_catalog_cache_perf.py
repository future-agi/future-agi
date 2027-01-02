"""Focused regression tests for connector catalog cache single-flight and client reuse."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.services import connector_oauth_clients, connector_oauth_readiness
from agentcc.views import connector_catalog as catalog_views


def _catalog_file(tmp_path: Path, *, version: str = "v1") -> Path:
    path = tmp_path / "catalog.json"
    path.write_text(
        json.dumps(
            {
                "version": version,
                "sha256": "sha",
                "sourceCommit": "commit",
                "apps": [
                    {
                        "id": f"app-{i}",
                        "name": f"App {i}",
                        "providers": (
                            [
                                {
                                    "id": "provider-0",
                                    "app": "app-0",
                                    "auth": {
                                        "kind": "oauth2",
                                        "oauth2": {"registration": ["preregistered"]},
                                    },
                                }
                            ]
                            if i == 0
                            else []
                        ),
                    }
                    for i in range(40)
                ],
                "providers": [],
            }
        )
    )
    return path


def _reset() -> None:
    catalog_views.clear_catalog_cache()


@pytest.mark.unit
def test_catalog_cold_load_is_single_flight(tmp_path, monkeypatch):
    path = _catalog_file(tmp_path)
    monkeypatch.setattr(catalog_views, "bundle_path", lambda: path)
    monkeypatch.setattr(catalog_views, "load_platform_clients", lambda: {})
    _reset()

    reads = 0
    enrichments = 0
    reads_lock = threading.Lock()
    original_read = catalog_views._catalog_service.read_bundle_json
    original_enrich = catalog_views.enrich_app_one_click

    def read_once(bundle_path):
        nonlocal reads
        with reads_lock:
            reads += 1
        time.sleep(0.08)
        return original_read(bundle_path)

    def enrich_once(app, **kwargs):
        nonlocal enrichments
        with reads_lock:
            enrichments += 1
        return original_enrich(app, **kwargs)

    ready = threading.Barrier(8)

    def load():
        ready.wait()
        return catalog_views._load_catalog_bundle()

    with (
        patch.object(
            catalog_views._catalog_service, "read_bundle_json", side_effect=read_once
        ),
        patch.object(catalog_views, "enrich_app_one_click", side_effect=enrich_once),
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        bundles = list(pool.map(lambda _unused: load(), range(8)))

    assert reads == 1
    assert enrichments == 40
    assert all(bundle == bundles[0] for bundle in bundles)
    assert len(bundles[0]["apps"]) == 40


@pytest.mark.unit
def test_catalog_rebuild_loads_platform_clients_once_for_all_apps(
    tmp_path, monkeypatch
):
    path = _catalog_file(tmp_path)
    monkeypatch.setattr(catalog_views, "bundle_path", lambda: path)
    clients = {"example": object()}
    calls = 0

    def load_clients():
        nonlocal calls
        calls += 1
        return clients

    with (
        patch.object(
            connector_oauth_clients,
            "load_platform_clients",
            side_effect=load_clients,
            create=True,
        ),
        patch.object(
            connector_oauth_readiness,
            "load_platform_clients",
            side_effect=load_clients,
        ),
        patch.object(catalog_views, "load_platform_clients", side_effect=load_clients),
    ):
        _reset()
        bundle = catalog_views._load_catalog_bundle()

    assert len(bundle["apps"]) == 40
    assert calls == 1


@pytest.mark.unit
def test_catalog_cache_refreshes_on_mtime_env_flag_and_clear(tmp_path, monkeypatch):
    path = _catalog_file(tmp_path, version="v1")
    monkeypatch.setattr(catalog_views, "bundle_path", lambda: path)
    monkeypatch.setattr(catalog_views, "load_platform_clients", lambda: {})
    _reset()

    first = catalog_views._load_catalog_bundle()
    path.write_text(path.read_text().replace('"v1"', '"v2"'))
    now = time.time_ns() + 5_000_000
    import os

    os.utime(path, ns=(now, now))
    second = catalog_views._load_catalog_bundle()
    assert first["version"] == "v1"
    assert second["version"] == "v2"

    monkeypatch.setenv("MANAGED_VENDOR_KEY_APP_0", "configured")
    third = catalog_views._load_catalog_bundle()
    assert third is not second

    catalog_views.clear_catalog_cache()
    fourth = catalog_views._load_catalog_bundle()
    assert fourth is not third


@pytest.mark.unit
def test_catalog_rebuild_error_releases_single_flight_lock(tmp_path, monkeypatch):
    path = _catalog_file(tmp_path)
    monkeypatch.setattr(catalog_views, "bundle_path", lambda: path)
    monkeypatch.setattr(catalog_views, "load_platform_clients", lambda: {})
    _reset()

    original_read = catalog_views._catalog_service.read_bundle_json
    failed = True

    def flaky_read(bundle_path):
        nonlocal failed
        if failed:
            failed = False
            raise OSError("synthetic read failure")
        return original_read(bundle_path)

    with patch.object(
        catalog_views._catalog_service, "read_bundle_json", side_effect=flaky_read
    ):
        empty = catalog_views._load_catalog_bundle()
        recovered = catalog_views._load_catalog_bundle()

    assert empty["apps"] == []
    assert len(recovered["apps"]) == 40
