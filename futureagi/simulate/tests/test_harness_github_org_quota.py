"""Per-organization fairness caps for shared GitHub credentials and tenant read metering."""

from __future__ import annotations

import importlib.util
import sys
import types
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


def _has_real_django() -> bool:
    try:
        import django
        from django.conf import settings

        return bool(getattr(django, "__file__", None) and settings.configured)
    except ImportError:
        return False


class _MemoryCache:
    def __init__(self) -> None:
        self._store: dict[str, Any] = {}

    def clear(self) -> None:
        self._store.clear()

    def get(self, key: str, default: Any = None) -> Any:
        return self._store.get(key, default)

    def set(self, key: str, value: Any, timeout: int | None = None) -> None:
        del timeout
        self._store[key] = value

    def add(self, key: str, value: Any, timeout: int | None = None) -> bool:
        del timeout
        if key in self._store:
            return False
        self._store[key] = value
        return True

    def incr(self, key: str, delta: int = 1) -> int:
        if key not in self._store:
            raise ValueError(f"Key {key!r} not found")
        new_val = int(self._store[key]) + delta
        self._store[key] = new_val
        return new_val


def _load_harness_github():
    if _has_real_django():
        from django.core.cache import cache

        from simulate.services import harness_github as github
        from simulate.services.hosted_harness import HostedHarnessError

        return github, HostedHarnessError, cache, None

    if "simulate.services.harness_github" in sys.modules:
        github = sys.modules["simulate.services.harness_github"]
        return (
            github,
            sys.modules["simulate.services.hosted_harness"].HostedHarnessError,
            sys.modules["django.core.cache"].cache,
            sys.modules["django.conf"].settings,
        )

    # Standalone import with minimal Django/simulate stubs (zero Model.objects mutation).
    import re

    mem_cache = _MemoryCache()
    fake_settings = types.SimpleNamespace(
        GITHUB_API_ENDPOINT="https://api.github.com",
        GITHUB_APP_FALLBACK_INSTALLATION_ID="fallback-inst",
        HARNESS_GITHUB_WORKSPACE_HOURLY_LIMIT=200,
        HARNESS_GITHUB_ORG_HOURLY_LIMIT=200,
        HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT=15,
        HARNESS_GITHUB_SHARED_FALLBACK_ORG_HOURLY_LIMIT=200,
    )

    class _HostedHarnessError(Exception):
        def __init__(
            self,
            code: str,
            message: str,
            *,
            status_code: int = 400,
            retryable: bool = False,
            details: dict | None = None,
        ) -> None:
            super().__init__(message)
            self.code = code
            self.message = message
            self.status_code = status_code
            self.retryable = retryable
            self.details = details or {}

    class _HostedSourceAcquirer:
        _REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
        _REF = re.compile(r"^[A-Za-z0-9_./-]+$")

    stubs: dict[str, types.ModuleType] = {}

    def _mod(name: str, **attrs: object) -> types.ModuleType:
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        stubs[name] = m
        return m

    _mod("django")
    _mod("django.conf", settings=fake_settings)
    _mod("django.core")
    _mod("django.core.cache", cache=mem_cache)
    _mod("simulate")
    _mod("simulate.services")
    _mod("simulate.services.hosted_harness", HostedHarnessError=_HostedHarnessError)
    _mod(
        "simulate.services.hosted_harness_gateway",
        HostedSourceAcquirer=_HostedSourceAcquirer,
    )
    _mod("integrations")
    _mod("integrations.services")
    _mod(
        "integrations.services.github_app",
        GitHubAppError=RuntimeError,
        fallback_read_token=lambda: None,
        installation_token=lambda _inst: None,
        revoke_installation_token=lambda _tok: None,
        forget_fallback_read_token=lambda: None,
    )

    for name, mod in stubs.items():
        sys.modules.setdefault(name, mod)

    target = Path(__file__).resolve().parents[1] / "services" / "harness_github.py"
    spec = importlib.util.spec_from_file_location(
        "simulate.services.harness_github", target
    )
    assert spec is not None and spec.loader is not None
    github = importlib.util.module_from_spec(spec)
    sys.modules["simulate.services.harness_github"] = github
    spec.loader.exec_module(github)
    return github, _HostedHarnessError, mem_cache, fake_settings


def _response(
    status_code: int = 200, *, body: object = "a" * 40, headers: dict | None = None
):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = body
    resp.json.return_value = body
    return resp


def _override_setting(
    monkeypatch, fake_settings, settings_fixture, name: str, value: object
) -> None:
    if fake_settings is not None:
        monkeypatch.setattr(fake_settings, name, value, raising=False)
    else:
        monkeypatch.setattr(settings_fixture, name, value, raising=False)


def test_shared_anonymous_org_cap_isolates_unrelated_organizations(
    monkeypatch, request
):
    github, _err_cls, cache_obj, fake_settings = _load_harness_github()
    cache_obj.clear()
    settings_fixture = (
        request.getfixturevalue("settings") if fake_settings is None else None
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT",
        2,
    )

    with (
        patch.object(github, "_workspace_installation", return_value=None),
        patch(
            "integrations.services.github_app.fallback_read_token", return_value=None
        ),
        patch.object(
            github.requests,
            "get",
            side_effect=[_response(), _response(), _response()],
        ) as mock_get,
    ):
        with github.read_credential("org-a", "ws-a", allow_public=True) as cred_a:
            assert (
                github.github_get(
                    "/repos/acme/one",
                    accept="application/vnd.github.sha",
                    credential=cred_a,
                    purpose="connect",
                ).status
                == "ok"
            )
            assert (
                github.github_get(
                    "/repos/acme/two",
                    accept="application/vnd.github.sha",
                    credential=cred_a,
                    purpose="connect",
                ).status
                == "ok"
            )
            limited = github.github_get(
                "/repos/acme/three",
                accept="application/vnd.github.sha",
                credential=cred_a,
                purpose="connect",
            )

        assert limited.status == "org_rate_limited"
        refused = github.read_refused(limited.status, limited.reset_at)
        assert refused is not None
        assert refused.code == "github_shared_org_limit"
        assert refused.status_code == 429
        assert refused.retryable is True
        assert "Settings > Integrations" in refused.message
        assert "remove the shared limit" in refused.message
        assert limited.reset_at is not None
        assert mock_get.call_count == 2

        with github.read_credential("org-b", "ws-b", allow_public=True) as cred_b:
            assert github.waiting_until(cred_b) is None
            other = github.github_get(
                "/repos/other/repo",
                accept="application/vnd.github.sha",
                credential=cred_b,
                purpose="connect",
            )

        assert other.status == "ok"
        assert mock_get.call_count == 3


def test_shared_fallback_org_cap_isolates_orgs_and_exempts_workspace_owned(
    monkeypatch, request
):
    github, _err_cls, cache_obj, fake_settings = _load_harness_github()
    cache_obj.clear()
    settings_fixture = (
        request.getfixturevalue("settings") if fake_settings is None else None
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "GITHUB_APP_FALLBACK_INSTALLATION_ID",
        "fallback-inst",
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_SHARED_FALLBACK_ORG_HOURLY_LIMIT",
        2,
    )

    with (
        patch.object(github, "_workspace_installation", return_value=None),
        patch(
            "integrations.services.github_app.fallback_read_token",
            return_value="fallback-tok",
        ),
        patch.object(
            github.requests,
            "get",
            side_effect=[
                _response(),
                _response(),
                _response(),
                _response(),
                _response(),
                _response(),
            ],
        ) as mock_get,
    ):
        with github.read_credential("org-a", "ws-a") as cred_a:
            assert (
                github.github_get(
                    "/repos/acme/1", accept="a", credential=cred_a, purpose="connect"
                ).status
                == "ok"
            )
            assert (
                github.github_get(
                    "/repos/acme/2", accept="a", credential=cred_a, purpose="connect"
                ).status
                == "ok"
            )
            limited = github.github_get(
                "/repos/acme/3", accept="a", credential=cred_a, purpose="connect"
            )
        assert limited.status == "org_rate_limited"
        refused = github.read_refused(limited.status, limited.reset_at)
        assert refused is not None
        assert refused.code == "github_shared_org_limit"
        assert refused.status_code == 429
        assert refused.retryable is True
        assert "Settings > Integrations" in refused.message
        assert "remove the shared limit" in refused.message
        assert mock_get.call_count == 2

        with github.read_credential("org-b", "ws-b") as cred_b:
            assert (
                github.github_get(
                    "/repos/other/1", accept="a", credential=cred_b, purpose="connect"
                ).status
                == "ok"
            )
        assert mock_get.call_count == 3

        owned = github.ReadCredential(
            "own-tok", "inst-own", workspace_owned=True, organization_id="org-own"
        )
        for idx in range(3):
            assert (
                github.github_get(
                    f"/repos/own/{idx}", accept="a", credential=owned, purpose="connect"
                ).status
                == "ok"
            )
        assert mock_get.call_count == 6


def test_background_read_allowed_reserves_shared_org_headroom_for_interactive(
    monkeypatch, request
):
    github, _err_cls, cache_obj, fake_settings = _load_harness_github()
    cache_obj.clear()
    settings_fixture = (
        request.getfixturevalue("settings") if fake_settings is None else None
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT",
        5,
    )

    with (
        patch.object(github, "_workspace_installation", return_value=None),
        patch(
            "integrations.services.github_app.fallback_read_token", return_value=None
        ),
        patch.object(
            github.requests, "get", side_effect=[_response() for _ in range(5)]
        ),
        github.read_credential("org-a", "ws-a", allow_public=True) as cred_a,
        github.read_credential("org-b", "ws-b", allow_public=True) as cred_b,
    ):
        for idx in range(4):
            assert github.background_read_allowed(cred_a) is True
            assert (
                github.github_get(
                    f"/repos/acme/{idx}", accept="a", credential=cred_a, purpose="poll"
                ).status
                == "ok"
            )
        # 4 of 5 used (80%): background polling yields the remaining interactive slot.
        assert github.background_read_allowed(cred_a) is False
        assert github.background_read_allowed(cred_b) is True
        assert (
            github.github_get(
                "/repos/acme/interactive",
                accept="a",
                credential=cred_a,
                purpose="connect",
            ).status
            == "ok"
        )


def test_take_workspace_read_enforces_organization_hourly_limit_across_workspaces(
    monkeypatch, request
):
    github, err_cls, cache_obj, fake_settings = _load_harness_github()
    cache_obj.clear()
    settings_fixture = (
        request.getfixturevalue("settings") if fake_settings is None else None
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_WORKSPACE_HOURLY_LIMIT",
        5,
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_ORG_HOURLY_LIMIT",
        3,
    )

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_1 = uuid.uuid4()
    ws_2 = uuid.uuid4()
    ws_b = uuid.uuid4()

    github.take_workspace_read(ws_1, organization_id=org_a)
    github.take_workspace_read(ws_1, organization_id=org_a)
    github.take_workspace_read(ws_2, organization_id=org_a)

    with pytest.raises(err_cls) as exc_info:
        github.take_workspace_read(ws_2, organization_id=org_a)
    err = exc_info.value
    assert err.code == "github_organization_limit"
    assert err.status_code == 429
    assert err.retryable is True
    assert 0 < err.details["retry_after"] <= 3600
    assert "Settings > Integrations" in err.message

    # Unrelated organization is unaffected.
    github.take_workspace_read(ws_b, organization_id=org_b)


def _ensure_stub_module(name: str, **attrs: Any) -> types.ModuleType:
    parts = name.split(".")
    for idx in range(1, len(parts) + 1):
        sub = ".".join(parts[:idx])
        mod = sys.modules.get(sub)
        if mod is None:
            mod = types.ModuleType(sub)
            if idx < len(parts):
                mod.__path__ = []
            sys.modules[sub] = mod
        elif idx < len(parts) and not hasattr(mod, "__path__"):
            mod.__path__ = []
    target = sys.modules[name]
    for key, val in attrs.items():
        if not hasattr(target, key):
            setattr(target, key, val)
    return target


def test_agent_fix_tree_listing_enforces_organization_quota(monkeypatch, request):
    github, _err_cls, cache_obj, fake_settings = _load_harness_github()
    cache_obj.clear()
    settings_fixture = (
        request.getfixturevalue("settings") if fake_settings is None else None
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT",
        1,
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_ORG_HOURLY_LIMIT",
        10,
    )

    if _has_real_django():
        from simulate.services import agent_fix_tree
    else:
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class _TreeSize:
            files: int
            bytes: int
            entries: int = 0
            complete: bool = False

        _ensure_stub_module("django.db.models", F=MagicMock(), Q=MagicMock())
        _ensure_stub_module(
            "simulate.models",
            HarnessAgentVersionRuntime=MagicMock(),
            HostedHarnessJob=MagicMock(),
        )
        _ensure_stub_module(
            "simulate.services.agent_fix_tree_counts",
            CACHE_ERRORS=(),
            TreeSize=_TreeSize,
            archive_size_key=MagicMock(),
            checkout_size_key=MagicMock(),
            keep_size=lambda _key, _size: None,
            kept_size=lambda _key: None,
        )
        _ensure_stub_module(
            "simulate.services.code_archives",
            commit_archive_record=MagicMock(),
            read_commit_archive=MagicMock(),
        )
        _ensure_stub_module(
            "simulate.services.harness_agent_versions",
            own_credential_set=MagicMock(),
        )
        _ensure_stub_module(
            "simulate.services.harness_versioning.versions",
            pins_runs=MagicMock(),
        )
        _ensure_stub_module(
            "simulate.services.hosted_harness_gateway",
            GitHubAppTokenProvider=MagicMock(),
        )
        sys.modules["simulate.services.harness_github"] = github
        spec = importlib.util.spec_from_file_location(
            "simulate.services.agent_fix_tree",
            Path(__file__).resolve().parents[1] / "services" / "agent_fix_tree.py",
        )
        assert spec is not None and spec.loader is not None
        agent_fix_tree = importlib.util.module_from_spec(spec)
        sys.modules["simulate.services.agent_fix_tree"] = agent_fix_tree
        spec.loader.exec_module(agent_fix_tree)

    org_a = uuid.uuid4()
    ws_a = uuid.uuid4()
    tree_1 = agent_fix_tree.PinnedTree(
        repository="acme/public",
        commit="a" * 40,
        private=False,
        installation_id=None,
        organization_id=org_a,
        workspace_id=ws_a,
    )
    tree_2 = agent_fix_tree.PinnedTree(
        repository="acme/public",
        commit="b" * 40,
        private=False,
        installation_id=None,
        organization_id=org_a,
        workspace_id=ws_a,
    )

    with agent_fix_tree._listing_credential(tree_1) as cred:
        assert cred.anonymous_public is True
        assert cred.organization_id == str(org_a)

    recorded_take: list[tuple[Any, Any]] = []
    real_take = github.take_workspace_read

    def _spy_take(workspace_id: Any, organization_id: Any = None) -> None:
        recorded_take.append((workspace_id, organization_id))
        real_take(workspace_id, organization_id=organization_id)

    with (
        patch.object(agent_fix_tree, "_access_blocker", return_value=None),
        patch.object(agent_fix_tree, "kept_size", return_value=None),
        patch.object(agent_fix_tree, "keep_size"),
        patch.object(agent_fix_tree, "take_workspace_read", side_effect=_spy_take),
        patch.object(
            github.requests,
            "get",
            return_value=_response(body={"tree": [], "truncated": False}),
        ) as mock_get,
    ):
        first = agent_fix_tree.listed_tree_size(tree_1)
        second = agent_fix_tree.listed_tree_size(tree_2)

    assert first is not None
    assert second is None
    assert mock_get.call_count == 1
    assert recorded_take == [(ws_a, org_a), (ws_a, org_a)]


def test_poll_group_head_tries_next_org_when_first_org_hits_shared_cap(
    monkeypatch, request
):
    from contextlib import ExitStack
    from types import SimpleNamespace

    github, _err_cls, cache_obj, fake_settings = _load_harness_github()
    cache_obj.clear()
    settings_fixture = (
        request.getfixturevalue("settings") if fake_settings is None else None
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT",
        2,
    )
    _override_setting(
        monkeypatch,
        fake_settings,
        settings_fixture,
        "HARNESS_GITHUB_SHARED_BACKGROUND_ORG_HOURLY_LIMIT",
        1,
    )

    if _has_real_django():
        from simulate.services import harness_agent_changes as hac
    else:
        _ensure_stub_module("django.db", transaction=MagicMock())
        _ensure_stub_module("django.db.models", Q=MagicMock())
        _ensure_stub_module("django.utils.timezone", now=MagicMock())
        _ensure_stub_module("django.utils.dateparse", parse_datetime=MagicMock())
        _ensure_stub_module(
            "simulate.models",
            AgentDefinition=MagicMock(),
            AgentVersion=MagicMock(),
            HarnessAgentVersionRuntime=MagicMock(),
            HostedHarnessJob=MagicMock(),
        )
        _ensure_stub_module(
            "simulate.services.harness_agent_versions",
            CONNECTED_OWNER="connected",
            _agent_versions_unavailable=MagicMock(),
            _busy=MagicMock(),
            _default_lineage=MagicMock(),
            _moved_by_hand_since=MagicMock(),
            _outstanding_request=MagicMock(),
            _requested_at=MagicMock(),
            _side_row=MagicMock(),
            agent_definition_owner=MagicMock(),
            create_agent_version=MagicMock(),
            environment_owned=MagicMock(),
            next_version_number=MagicMock(),
            queue_check=MagicMock(),
            requested_here=MagicMock(),
            uploaded_fingerprint=MagicMock(),
        )
        sys.modules["simulate.services.harness_github"] = github
        spec = importlib.util.spec_from_file_location(
            "simulate.services.harness_agent_changes",
            Path(__file__).resolve().parents[1]
            / "services"
            / "harness_agent_changes.py",
        )
        assert spec is not None and spec.loader is not None
        hac = importlib.util.module_from_spec(spec)
        sys.modules["simulate.services.harness_agent_changes"] = hac
        spec.loader.exec_module(hac)

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    src_a = SimpleNamespace(
        organization_id=org_a, workspace_id=uuid.uuid4(), installation_id=None
    )
    src_b = SimpleNamespace(
        organization_id=org_b, workspace_id=uuid.uuid4(), installation_id=None
    )

    with (
        patch.object(github, "_workspace_installation", return_value=None),
        patch(
            "integrations.services.github_app.fallback_read_token", return_value=None
        ),
        patch.object(github.requests, "get", return_value=_response()),
    ):
        with github.read_credential(org_a, src_a.workspace_id, allow_public=True) as ca:
            assert (
                github.github_get(
                    "/repos/acme/pre", accept="a", credential=ca, purpose="poll"
                ).status
                == "ok"
            )
            assert github.background_read_allowed(ca) is False

        called_orgs: list[tuple[Any, Any]] = []

        def _fake_read_head(watched, *, purpose="poll", credential=None):
            del purpose
            called_orgs.append((watched.organization_id, credential.organization_id))
            return hac.HeadResult("ok", "a" * 40)

        with (
            patch.object(hac, "read_head", side_effect=_fake_read_head),
            ExitStack() as held,
        ):
            credentials: dict[tuple[Any, Any], Any] = {}
            head = hac._poll_group_head(
                held, credentials, [src_a, src_b], purpose="poll"
            )

    assert head.status == "ok"
    assert head.sha == "a" * 40
    assert called_orgs == [(org_b, str(org_b))]


def test_shared_org_limits_are_env_backed_and_sized_for_polling():
    github, _err_cls, _cache_obj, _fake_settings = _load_harness_github()
    settings_src = (
        Path(__file__).resolve().parents[2] / "tfc" / "settings" / "settings.py"
    ).read_text()
    for name in (
        "HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT",
        "HARNESS_GITHUB_SHARED_BACKGROUND_ORG_HOURLY_LIMIT",
        "HARNESS_GITHUB_SHARED_FALLBACK_ORG_HOURLY_LIMIT",
        "HARNESS_GITHUB_ORG_HOURLY_LIMIT",
    ):
        assert f"{name} = _env_int(" in settings_src

    assert github._SHARED_ANONYMOUS_ORG_HOURLY_LIMIT >= 24
    assert github._SHARED_BACKGROUND_ORG_HOURLY_LIMIT <= (
        github._SHARED_ANONYMOUS_ORG_HOURLY_LIMIT - 12
    )
    assert github._SHARED_FALLBACK_ORG_HOURLY_LIMIT >= 500

    err = github.read_refused("org_rate_limited", reset_at=None)
    assert err is not None
    assert err.code == "github_shared_org_limit"
    assert err.status_code == 429
    assert err.retryable is True
    assert err.details["retry_after"] >= 60
    if hasattr(err, "headers"):
        assert "Retry-After" in err.headers()
    assert (
        "connect GitHub in Settings > Integrations to remove the shared limit"
        in err.message
    )
