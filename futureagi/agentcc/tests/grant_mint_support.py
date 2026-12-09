"""Test support for the deployment-grant mint, which needs the host assertion of the
signed-in person who starts it (``purpose`` ``agentcc.deployment_grants.mint``).

Every key and assertion here is generated at run time.
"""

import functools

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.omega_session import HostAssertionSigner

PURPOSE = "agentcc.deployment_grants.mint"
ASSERTION_HEADER = "HTTP_X_HOST_ASSERTION"
ISSUER = "https://fa.example.com/omega"
KEY_ID = "fa-host-grant-test-1"


@functools.lru_cache(maxsize=1)
def the_signer():
    """One throwaway signing key per test process."""
    return HostAssertionSigner(
        issuer=ISSUER,
        key_id=KEY_ID,
        private_key=rsa.generate_private_key(public_exponent=65537, key_size=2048),
    )


def install_signer(monkeypatch):
    """Make the verifier trust the throwaway key; returns its signer."""
    from agentcc.services import ee_host_assertion

    signer = the_signer()
    monkeypatch.setattr(ee_host_assertion, "load_signer", lambda: signer)
    return signer


@pytest.fixture(autouse=True)
def grant_signer(monkeypatch):
    return install_signer(monkeypatch)


@pytest.fixture
def grant_private_key():  # kept for importers; the key lives in the_signer()
    return the_signer().private_key


def live_session(person):
    """A live browser session of ``person``: its access token row."""
    return AuthToken.objects.create(
        user=person,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )


def person_assertion(signer, person, org, workspace, *, purpose=PURPOSE, **kw):
    """A fresh host assertion (own jti) of ``person``'s live session."""
    sid = kw.pop("sid", None) or str(live_session(person).id)
    issued = signer.issue(
        subject=str(person.id),
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        role=kw.pop("role", "owner"),
        audience="omega-squad",
        auth_method=kw.pop("auth_method", "session"),
        credential_id=sid,
        purpose=purpose,
        **kw,
    )
    return issued["accessToken"]


def attesting(client, org, person):
    """``client`` whose grant mints (POST .../grants/) each carry a fresh assertion of
    ``person``, as EE forwards the one of its signed-in person."""
    from accounts.models.workspace import Workspace

    post = client.post

    def post_with_assertion(path, *args, **extra):
        if path.rstrip("/").endswith("/grants") and ASSERTION_HEADER not in extra:
            workspace = Workspace.no_workspace_objects.filter(organization=org).first()
            extra[ASSERTION_HEADER] = person_assertion(
                the_signer(), person, org, workspace
            )
        return post(path, *args, **extra)

    client.post = post_with_assertion
    return client
