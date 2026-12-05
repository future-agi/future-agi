"""The admin URL namespace follows the backend deployment settings."""

import re
from contextlib import contextmanager
from importlib import reload

import pytest
from django.test import override_settings
from django.urls import clear_url_caches, resolve, reverse

from tfc.tests.test_settings_env import _load_settings

pytestmark = pytest.mark.unit


@contextmanager
def mount_admin(**settings):
    try:
        with override_settings(**settings):
            reload_urls()
            yield
    finally:
        reload_urls()


def reload_urls():
    import tfc.urls

    reload(tfc.urls)
    clear_url_caches()


def load_admin_settings(monkeypatch, deployment, **env):
    for name in ("DJANGO_ADMIN_ENABLED", "DJANGO_ADMIN_PATH"):
        monkeypatch.delenv(name, raising=False)
    return _load_settings(
        ["DJANGO_ADMIN_ENABLED", "DJANGO_ADMIN_PATH"],
        DJANGO_SETTINGS_MODULE="tfc.settings.settings",
        CLOUD_DEPLOYMENT=deployment,
        **env,
    )


@pytest.mark.parametrize(
    ("deployment", "enabled"),
    [("", True), ("US", False), (" eu ", False), ("DEV", False)],
)
def test_admin_defaults(monkeypatch, deployment, enabled):
    result = load_admin_settings(monkeypatch, deployment)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == f"{enabled} admin/"


@pytest.mark.parametrize(
    ("deployment", "switch", "enabled"), [("US", "true", True), ("", "false", False)]
)
def test_admin_explicit_override(monkeypatch, deployment, switch, enabled):
    result = load_admin_settings(
        monkeypatch,
        deployment,
        DJANGO_ADMIN_ENABLED=switch,
        DJANGO_ADMIN_PATH="ops/staff/",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == f"{enabled} ops/staff/"


def test_cors_exclusion_follows_the_admin_path():
    result = _load_settings(
        ["CORS_URLS_REGEX"], DJANGO_ADMIN_ENABLED="true", DJANGO_ADMIN_PATH="ops.staff/"
    )
    assert result.returncode == 0, result.stderr
    pattern = result.stdout.splitlines()[-1]
    assert not re.match(pattern, "/ops.staff")
    assert not re.match(pattern, "/ops.staff/login/")
    assert re.match(pattern, "/ops-staff/login/")
    assert re.match(pattern, "/admin/login/")


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/",
        "/ops/",
        "ops",
        "https://example.invalid/",
        "../ops/",
        "api/",
        "telemetry/staff/",
    ],
)
def test_invalid_admin_path_refuses_to_load(monkeypatch, path):
    result = load_admin_settings(monkeypatch, "US", DJANGO_ADMIN_PATH=path)
    assert result.returncode != 0
    assert "ImproperlyConfigured: DJANGO_ADMIN_PATH must be" in result.stderr


@pytest.mark.django_db
def test_self_hosted_admin_login(client):
    with mount_admin(DJANGO_ADMIN_ENABLED=True, DJANGO_ADMIN_PATH="admin/"):
        assert reverse("admin:login") == "/admin/login/"
        assert client.get("/admin/login/").status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path",
    [
        "/admin/",
        "/admin/login/",
        "/admin/accounts/sosloginproxy/",
        "/admin/accounts/sosloginproxy/login/",
    ],
)
def test_hosted_admin_is_not_mounted(client, path):
    with mount_admin(DJANGO_ADMIN_ENABLED=False, DJANGO_ADMIN_PATH="admin/"):
        assert client.get(path).status_code == 404


@pytest.mark.django_db
def test_custom_admin_path(client):
    with mount_admin(DJANGO_ADMIN_ENABLED=True, DJANGO_ADMIN_PATH="ops/staff/"):
        assert client.get("/ops/staff/login/").status_code == 200
        assert reverse("admin:login") == "/ops/staff/login/"
        sos_url = reverse("admin:accounts_sosloginproxy_changelist")
        assert sos_url == "/ops/staff/accounts/sosloginproxy/"
        assert resolve(sos_url).namespace == "admin"
        assert client.get("/admin/login/").status_code == 404
