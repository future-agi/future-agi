"""RL UI and harness views keep support sessions read-only."""

from __future__ import annotations

import uuid

import pytest
from django.test import override_settings
from django.urls import URLPattern, URLResolver
from rest_framework import status
from rest_framework.permissions import SAFE_METHODS
from rest_framework.test import APIRequestFactory

from accounts.authentication import APIKeyAuthentication
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from simulate import urls as simulate_urls
from simulate.services.harness_scenarios import index_scenarios
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from tfc.tests.sign_in import SignedInClient, sign_in

# RL and harness view module prefixes covered by the support-session write guardrail.
_RL_AND_HARNESS_MODULE_PREFIXES = (
    "simulate.views.rl_",
    "simulate.views.harness_",
    "simulate.views.hosted_harness",
    "simulate.views.suite_schedules",
)

# Covered in open PRs #18304 (suite_schedules.py) and #18415 (harness_scenario_tags.py).
_OPEN_PR_EXEMPT_VIEWS = frozenset(
    {
        "simulate.views.suite_schedules.SuiteScheduleViewSet",
        "simulate.views.harness_scenario_tags.HarnessScenarioTagViewSet",
    }
)


def _iter_url_patterns(patterns):
    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _iter_url_patterns(entry.url_patterns)
        elif isinstance(entry, URLPattern):
            yield entry


def _accepts_support_jwt(view_cls) -> bool:
    """Whether a view accepts user JWT authentication (where a support session can sign in)."""
    auth_classes = getattr(view_cls, "authentication_classes", None)
    if auth_classes is None:
        return True
    return any(cls is APIKeyAuthentication for cls in auth_classes)


def _write_methods_for_pattern(pattern, view_cls) -> list[tuple[str, str | None]]:
    """Return ``(HTTP_METHOD, viewset_action_or_None)`` pairs for non-safe methods on a URL."""
    callback = pattern.callback
    actions = getattr(callback, "actions", None)
    if isinstance(actions, dict):
        return [
            (method.upper(), action_name)
            for method, action_name in actions.items()
            if method.upper() not in SAFE_METHODS
        ]
    methods = []
    for method in getattr(view_cls, "http_method_names", ()):
        upper = method.upper()
        if upper not in SAFE_METHODS and hasattr(view_cls, method.lower()):
            methods.append((upper, None))
    return methods


def test_every_rl_and_harness_write_view_refuses_support_sessions():
    """Walk RL and harness URL patterns so new write views include RefusesSupportSession."""
    factory = APIRequestFactory()
    checked = set()
    missing = []

    for pattern in _iter_url_patterns(simulate_urls.urlpatterns):
        view_cls = getattr(pattern.callback, "cls", None)
        if view_cls is None:
            continue
        if not view_cls.__module__.startswith(_RL_AND_HARNESS_MODULE_PREFIXES):
            continue
        if not _accepts_support_jwt(view_cls):
            continue
        qualname = f"{view_cls.__module__}.{view_cls.__name__}"
        if qualname in _OPEN_PR_EXEMPT_VIEWS:
            continue

        for method, action_name in _write_methods_for_pattern(pattern, view_cls):
            checked.add(qualname)
            view = view_cls()
            view.request = factory.generic(method, "/")
            if action_name is not None:
                view.action = action_name
            perms = view.get_permissions()
            if not any(isinstance(p, RefusesSupportSession) for p in perms):
                missing.append(f"{qualname} [{method}] ({pattern.name})")

    assert len(checked) >= 15, f"Expected to check >=15 write views, got {len(checked)}"
    assert missing == [], (
        "RL and harness write views missing RefusesSupportSession:\n"
        + "\n".join(sorted(set(missing)))
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="simulate-rl-harness")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@pytest.mark.django_db
def test_support_session_refused_on_rl_and_harness_writes(user, workspace):
    env = _job(user, workspace, SUITE)
    support = _support_client(user, workspace)
    uid = uuid.uuid4()

    write_calls = [
        # _RlUiView
        ("post", "/simulate/api/rl-ui/workspace/runs/delete/", {}),
        ("delete", f"/simulate/api/rl-ui/{env.id}/runs/tr_{uid}/", None),
        ("post", f"/simulate/api/rl-ui/{env.id}/held-out/", {}),
        # HarnessCorporaView
        ("post", "/simulate/api/harness-corpora/", {}),
        # HarnessImageWorldViewSet
        ("post", "/simulate/api/harness-image-worlds/inspect/", {}),
        ("post", f"/simulate/api/harness-image-worlds/{uid}/review/", {}),
        ("post", f"/simulate/api/harness-image-worlds/{uid}/build/", {}),
        ("post", f"/simulate/api/harness-image-worlds/{uid}/prove/", {}),
        ("post", f"/simulate/api/harness-image-worlds/{uid}/publish/", {}),
        # HarnessNamedSuiteViewSet
        ("post", f"/simulate/api/harness-environments/{env.id}/named-suites/", {}),
        (
            "patch",
            f"/simulate/api/harness-environments/{env.id}/named-suites/{uid}/",
            {},
        ),
        (
            "delete",
            f"/simulate/api/harness-environments/{env.id}/named-suites/{uid}/",
            None,
        ),
        # Quality review views
        (
            "put",
            f"/simulate/api/harness-environments/{env.id}/scenarios/one/quality-review/",
            {},
        ),
        (
            "post",
            f"/simulate/api/harness-environments/{env.id}/scenarios/quality-review/bulk/",
            {},
        ),
        # HarnessReleaseViewSet
        ("post", "/simulate/api/harness-releases/catalogue/open-environments/", {}),
        ("post", "/simulate/api/harness-releases/catalogue/interest/", {}),
        ("post", "/simulate/api/harness-releases/fit/", {}),
        ("post", "/simulate/api/harness-releases/customize/", {}),
        ("post", f"/simulate/api/harness-releases/customize/{uid}/continue/", {}),
        # HarnessAdaptationViewSet
        ("post", "/simulate/api/harness-adaptations/", {}),
        ("post", f"/simulate/api/harness-adaptations/{uid}/approve/", {}),
        # HarnessHostedAgentViewSet
        ("post", "/simulate/api/harness-hosted-agents/", {}),
        # HarnessDesignViewSet
        ("post", "/simulate/api/harness-environment-designs/", {}),
        ("post", f"/simulate/api/harness-environment-designs/{uid}/continue/", {}),
        ("post", "/simulate/api/harness-environment-designs/documents/", {}),
        # HarnessReleasePublishingViewSet
        ("post", "/simulate/api/harness-releases/publishing/publish/", {}),
        ("post", "/simulate/api/harness-releases/publishing/install/", {}),
        # HarnessBenchmarkViewSet
        ("post", "/simulate/api/harness-benchmarks/imports/", {}),
        ("post", f"/simulate/api/harness-benchmarks/imports/{uid}/parity-check/", {}),
        ("post", f"/simulate/api/harness-benchmarks/imports/{uid}/parity-fix/", {}),
        ("post", f"/simulate/api/harness-benchmarks/imports/{uid}/lock/", {}),
        # HarnessSourceReviewViewSet
        ("post", "/simulate/api/harness-source-reviews/", {}),
        (
            "post",
            f"/simulate/api/harness-source-reviews/{uid}/scenario-generation/",
            {},
        ),
        ("post", f"/simulate/api/harness-source-reviews/{uid}/reprepare/", {}),
        ("post", f"/simulate/api/harness-source-reviews/{uid}/accept/", {}),
        ("post", f"/simulate/api/harness-source-reviews/{uid}/cancel/", {}),
    ]

    for method, url, payload in write_calls:
        fn = getattr(support, method)
        response = fn(url) if payload is None else fn(url, payload, format="json")
        _assert_support_refused(response)


@pytest.mark.django_db
@override_settings(HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED=True)
def test_support_session_still_reads_rl_and_harness_views(user, workspace):
    env = _job(user, workspace, SUITE)
    support = _support_client(user, workspace)

    for url in (
        "/simulate/api/rl-ui/workspace/runs/",
        "/simulate/api/harness-image-worlds/",
        f"/simulate/api/harness-environments/{env.id}/named-suites/",
        "/simulate/api/harness-releases/",
        "/simulate/api/harness-releases/publishing/installs/",
        "/simulate/api/harness-benchmarks/",
    ):
        response = support.get(url)
        assert response.status_code == status.HTTP_200_OK, (url, response.content)


@pytest.mark.django_db
def test_signed_in_member_passes_support_guard_on_named_suite_create(user, workspace):
    env = _job(user, workspace, SUITE)
    index_scenarios(env, SUITE)
    owner = sign_in(user, workspace=workspace)

    response = owner.post(
        f"/simulate/api/harness-environments/{env.id}/named-suites/",
        {"name": "Smoke", "scenario_keys": ["one"]},
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content

    review = owner.put(
        f"/simulate/api/harness-environments/{env.id}/scenarios/one/quality-review/",
        {"status": "looks_good"},
        format="json",
    )
    assert review.status_code == status.HTTP_200_OK, review.content
