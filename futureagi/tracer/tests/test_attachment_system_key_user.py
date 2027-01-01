"""An organization system key writes attachments as the user it acts as.

The attachment routes resolve that user with ``system_key_user``, the rule the
REST API uses. Every step of an upload checks it, whether the capture session
is new or already open.
"""

import uuid

import pytest

from accounts.models import User
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.api_key_user import system_key_user
from accounts.services.token_service import issue_tokens
from tfc.constants.roles import OrganizationRoles
from tracer.models.attachment import AttachmentUpload, CaptureSession
from tracer.models.project import Project
from tracer.tests import test_attachment_api as http

pytestmark = [pytest.mark.django_db, pytest.mark.unit]

api = http.api


def key_headers(api_key):
    return {
        "HTTP_X_API_KEY": api_key.api_key,
        "HTTP_X_SECRET_KEY": api_key.secret_key,
    }


def key_bootstrap(a, api_key, **overrides):
    body = {
        "schema_versions": [1],
        "project_name": a.project.name,
        "project_type": a.project.trace_type,
        "capture_session_id": str(uuid.uuid4()),
        "correlation_nonce": str(uuid.uuid4()),
        **overrides,
    }
    headers = {**key_headers(api_key), **http.key("bs")}
    return http.post(a, "/tracer/v1/attachment-sessions", body, headers), body


def key_initialize(a, api_key, session_body):
    body = http.upload_request(a, session_body)
    headers = {**key_headers(api_key), **http.key("up")}
    return http.post(a, f"{http.base(a)}/uploads", body, headers)


def later_owner(a):
    """A second active Owner, created after the user the system key acts as."""
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Later owner",
        organization=a.project.organization,
        organization_role=OrganizationRoles.OWNER,
    )
    http.member(owner, a.project.organization, a.project.workspace)
    return owner


def set_account_active(a, active):
    User.objects.filter(pk=a.user.pk).update(is_active=active)


def set_membership_active(a, active):
    OrganizationMembership.no_workspace_objects.filter(
        user=a.user, organization=a.project.organization
    ).update(is_active=active)


each_state = pytest.mark.parametrize(
    "set_active",
    [set_account_active, set_membership_active],
    ids=["account", "membership"],
)


def test_a_system_key_completes_an_upload(api):
    system = http.organization_key(api, "system")
    assert system_key_user(system) == api.user
    reply, session_body = key_bootstrap(api, system)
    http.ok(reply, 200, "BootstrapResponse")
    upload = http.ok(key_initialize(api, system, session_body), 201, "UploadResponse")
    http.ok(http.put_content(api, upload), 200, "StatusResponse")
    done = http.ok(http.complete(api, upload), 202, "StatusResponse")
    assert done["state"] == "validating"


def test_a_system_key_acts_as_a_member_linked_to_another_organization(api):
    system = http.organization_key(api, "system")
    elsewhere = Organization.objects.create(name="Elsewhere")
    User.objects.filter(pk=api.user.pk).update(organization=elsewhere)
    assert system_key_user(system) == api.user
    reply, session_body = key_bootstrap(api, system)
    http.ok(reply, 200, "BootstrapResponse")
    http.ok(key_initialize(api, system, session_body), 201, "UploadResponse")


@each_state
def test_every_upload_step_needs_the_system_keys_user(api, set_active):
    later_owner(api)
    system = http.organization_key(api, "system")
    assert system_key_user(system) == api.user
    reply, session_body = key_bootstrap(api, system)
    http.ok(reply, 200, "BootstrapResponse")
    sent = http.ok(key_initialize(api, system, session_body), 201, "UploadResponse")
    waiting = http.ok(key_initialize(api, system, session_body), 201, "UploadResponse")
    http.ok(http.put_content(api, sent), 200, "StatusResponse")
    stored = dict(api.store.objects)

    set_active(api, False)
    assert system_key_user(system) is None
    name = f"system-made-{uuid.uuid4().hex[:6]}"
    replies = {
        "bootstrap": key_bootstrap(api, system)[0],
        "bootstrap renewal": key_bootstrap(
            api,
            system,
            capture_session_id=session_body["capture_session_id"],
            correlation_nonce=session_body["correlation_nonce"],
        )[0],
        "bootstrap of a new project": key_bootstrap(api, system, project_name=name)[0],
        "initialize": key_initialize(api, system, session_body),
        "content": http.put_content(api, waiting),
        "complete": http.complete(api, sent),
    }
    for step, reply in replies.items():
        assert reply.status_code == 403, (step, reply.status_code)
        http.assert_error(reply, 403, "credential_scope_unsupported")
    assert CaptureSession.objects.filter(scope=api.scope).count() == 1
    assert not Project.no_workspace_objects.filter(name=name).exists()
    assert set(AttachmentUpload.objects.values_list("pk", "state")) == {
        (uuid.UUID(sent["upload_id"]), "pending_upload"),
        (uuid.UUID(waiting["upload_id"]), "pending_upload"),
    }
    assert api.store.objects == stored

    # The open session continues once its user is active in the organization.
    set_active(api, True)
    http.ok(http.put_content(api, waiting), 200, "StatusResponse")
    http.ok(http.complete(api, sent), 202, "StatusResponse")


@each_state
def test_other_callers_follow_their_own_user(api, set_active):
    owner = later_owner(api)
    personal = http.organization_key(api, "user", user=owner)
    set_active(api, False)

    reply, session_body = key_bootstrap(api, personal)
    http.ok(reply, 200, "BootstrapResponse")
    http.ok(key_initialize(api, personal, session_body), 201, "UploadResponse")

    token = issue_tokens(owner)["access"]
    reply, _, _, _ = http.initialize(api, token=token)
    http.ok(reply, 201, "UploadResponse")
