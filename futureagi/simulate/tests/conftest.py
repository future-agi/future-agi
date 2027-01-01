"""
Conftest for simulate app tests.
Provides fixtures specific to simulate models and test data.
"""

import os

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.temporal.testing import temporal_test_server_options  # noqa: F401

TEST_INTEGRATION_ENCRYPTION_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


@pytest.fixture
def dollar_credit_client(monkeypatch):
    """Every API client of the test counts credits in $1.00, as the web app does; a
    request that names another unit keeps it."""
    base_environ = APIClient._base_environ
    monkeypatch.setattr(
        APIClient,
        "_base_environ",
        lambda self, **request: base_environ(
            self, **{"HTTP_X_FI_CREDIT_UNIT": "usd_1", **request}
        ),
    )


@pytest.fixture(autouse=True)
def _no_github_code_digest(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.agent_versions._code_digest", lambda *args, **kwargs: None
    )


@pytest.fixture(autouse=True)
def _allow_fix_my_agent_in_simulate_tests(monkeypatch):
    """Allow FIX_MY_AGENT through tfc.ee_gating for simulate unit tests.

    Tests that exercise the Epoch license gate explicitly patch
    ``check_ee_feature`` or configure ``tfc.capabilities.service``.
    """
    from tfc import ee_gating

    real_check = ee_gating.check_ee_feature

    def _check(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) == ee_gating.EEFeature.FIX_MY_AGENT.value:
            return None
        return real_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", _check)


@pytest.fixture(autouse=True)
def set_integration_encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = TEST_INTEGRATION_ENCRYPTION_KEY


@pytest.fixture(autouse=True)
def stored_values_not_probed(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.harness_agent_versions._probe_values", lambda values: []
    )


@pytest.fixture(autouse=True)
def enable_harness_actors(settings):
    """Actors on, as the tests of the actors feature expect; a test of the off switch turns it off itself."""
    settings.HARNESS_ACTORS_ENABLED = True


@pytest.fixture(autouse=True)
def harness_public_base_url(settings):
    """A configured public URL, as hosted runs require; a test of the unset or plain
    HTTP case sets its own value."""
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"


@pytest.fixture(autouse=True)
def hosted_runner_configured(settings):
    """Configured sandbox and simulator-model credentials, as hosted run-plan
    preflight expects; tests of unconfigured runners override them explicitly."""
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "test-daytona-key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-test"
    settings.SIMULATOR_LLM_API_KEY = "test-simulator-key"


@pytest.fixture(autouse=True)
def set_workspace_context_fixture(request):
    """Ensure workspace context is set for each test via thread-local storage.

    Only applies to tests that use the workspace and organization fixtures.
    """
    if "workspace" in request.fixturenames and "organization" in request.fixturenames:
        workspace = request.getfixturevalue("workspace")
        organization = request.getfixturevalue("organization")
        set_workspace_context(workspace=workspace, organization=organization)
        yield
        clear_workspace_context()
    else:
        yield


@pytest.fixture
def readiness_on(settings):
    """Versioning and certifying on, with a clean cache: what run readiness reads. Opted in per module."""
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"
    cache.clear()


@pytest.fixture
def storage(monkeypatch):
    """Object storage held in memory; a module that defines its own keeps it."""
    from simulate.tests.test_harness_versioning_backfill import _RealisticStorage
    from tfc.utils import storage_client

    fake = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


@pytest.fixture
def moves_without_validation(monkeypatch):
    """Default-agent moves happen at once, as where a pairing cannot be validated. For a
    single test of that path only: with certifying on, a move waits for validation."""
    monkeypatch.setattr(
        "simulate.services.harness_versioning.validation.can_validate",
        lambda _environment, _agent_version_id: False,
    )


@pytest.fixture
def lock(user, workspace, storage, monkeypatch):
    """An RL trainer's environment: locked and published as sealed releases."""
    from simulate.tests.test_rl_front_door import published_lock

    return published_lock(user, workspace, storage, monkeypatch)


# Every RL route takes a person's key and an RL trainer key alike.
@pytest.fixture(params=["user", "rl_trainer"])
def trainer(request, user, workspace):
    """An RL trainer's stock client, holding an API key of ``workspace``."""
    from simulate.tests.test_rl_front_door import trainer_client

    return trainer_client(user, workspace, request.param)


@pytest.fixture
def source_tasks_async():
    """Opt out of source_review_tasks_inline: preparation and acceptance stay queued."""


@pytest.fixture(autouse=True)
def source_review_tasks_inline(request, monkeypatch):
    """Run source preparation and acceptance where they are dispatched, as one request did before.

    A test of the background hand-off asks for `source_tasks_async` instead.
    """
    if "source_tasks_async" in request.fixturenames:
        return
    from simulate.services import harness_source_reviews
    from simulate.tasks import environment_source_imports as tasks

    monkeypatch.setattr(
        harness_source_reviews,
        "_start_after_commit",
        lambda dispatch, *args: dispatch(*args),
    )

    def run_inline(task):
        def apply_async(args, **_options):
            # The request never sees the task's error, only the state it leaves.
            try:
                task._original_func(*args)
            except Exception:  # noqa: BLE001
                pass

        return apply_async

    for task in (
        tasks.prepare_environment_source_review,
        tasks.accept_environment_source_review,
    ):
        monkeypatch.setattr(task, "apply_async", run_inline(task))


@pytest.fixture(autouse=True)
def _clear_sandbox_provider_cooldown():
    """Prevent provider rate-limit cooldown written in one test from leaking into the next."""
    from simulate.services import sandbox_admission

    sandbox_admission.clear_provider_cooldown()
    yield
    sandbox_admission.clear_provider_cooldown()


@pytest.fixture
def signed_in_client(user, workspace):
    """API client carrying the user's own sign-in, as the web app sends it.

    ``auth_client`` forces the user in with no token, the way a connected app's
    call reaches the API, so endpoints that need the user's own sign-in refuse it.
    """
    from tfc.tests.sign_in import password_sign_in

    return password_sign_in(user, workspace)


@pytest.fixture(autouse=True)
def _ephemeral_sandbox_key_gateway(request, monkeypatch):
    """Provide a default in-memory ephemeral gateway key issuer for hosted-harness
    launches in simulate tests.

    Skipped for RL Path A tests (``test_rl_*.py`` outside Path B), where RL
    sessions fall back to the configured simulator key when
    ``AGENTCC_ADMIN_TOKEN`` is unset, and for ``test_sandbox_ephemeral_key.py``
    which directly tests key issuance without implicit admin/org fixtures.

    Tests that exercise missing admin credentials delete ``AGENTCC_ADMIN_TOKEN``
    (causing ``_build_gateway_admin_client`` to return ``None``); tests that
    exercise issuance failures or custom keys patch ``_build_gateway_admin_client``,
    ``issue_platform_sandbox_key``, or ``issue_ephemeral_sandbox_key`` directly.
    """
    module_name = request.path.name
    if module_name == "test_sandbox_ephemeral_key.py" or (
        module_name.startswith("test_rl_")
        and not module_name.startswith("test_rl_path_b")
    ):
        return

    from simulate.services import sandbox_ephemeral_key

    default_platform_org_id = "00000000-0000-4000-8000-00000000f100"

    class _TestEphemeralGatewayAdmin:
        def __init__(self) -> None:
            self._seq = 0

        def create_key(self, **_kwargs):
            self._seq += 1
            return {
                "id": f"test-ek-{self._seq}",
                "key": f"sk-ephemeral-test-{self._seq}",
            }

        def revoke_key(self, _key_id: str) -> None:
            return None

    admin = _TestEphemeralGatewayAdmin()
    real_build = sandbox_ephemeral_key._build_gateway_admin_client
    real_resolve_platform_org_id = sandbox_ephemeral_key._resolve_platform_org_id

    def _build():
        token = str(os.environ.get("AGENTCC_ADMIN_TOKEN") or "").strip()
        if not token:
            return None
        if token == "test-sandbox-admin-token":
            return admin
        return real_build()

    def _resolve_platform_org_id() -> str:
        resolved = real_resolve_platform_org_id()
        if resolved:
            return resolved
        token = str(os.environ.get("AGENTCC_ADMIN_TOKEN") or "").strip()
        if token == "test-sandbox-admin-token":
            return default_platform_org_id
        return ""

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "test-sandbox-admin-token")
    monkeypatch.setattr(sandbox_ephemeral_key, "_build_gateway_admin_client", _build)
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_platform_org_id", _resolve_platform_org_id
    )


@pytest.fixture(autouse=True)
def _fresh_sandbox_provider_cache():
    """get_sandbox_provider() caches one instance per configuration; tests swap
    SDK modules and settings, so each test starts and ends with an empty cache."""
    from simulate.services.hosted_sandbox.factory import (
        clear_sandbox_provider_cache,
    )

    clear_sandbox_provider_cache()
    yield
    clear_sandbox_provider_cache()
