"""FA-5: a grant's revoke takes a closed reason, and the lifecycle reasons
check the grant's stored subject.

``DELETE agent-keys/<parent>/grants/<grant_id>/`` needs a JSON body
``{reason, deployment?, revision?}``. ``reason`` is one of exactly five:

- ``deployment_superseded``, ``deployment_stopped`` and
  ``deployment_start_discarded`` are lifecycle reasons: they MUST carry the
  ``deployment`` (and the ``revision`` when the grant has one), compared with
  the grant's stored subject. A mismatch is 409 ``subject_mismatch`` and the
  grant is NOT revoked.
- ``grant_rejected`` and ``uncertain_orphan`` carry no subject (a subject sent
  with them is 400) and are checked only by binding: the credential's org and
  "this id is a grant of this parent". A grant whose stored subject differs
  from anything EE has is still revoked.

The reason is stored on the grant row (``revoked_reason``) and in the audit
entry; a cascade (parent revoke, credential revoke, workspace delete, console
revoke) records an internal reason EE never sends. Revoking a revoked grant is
200 with its stored reason, whatever the new reason says, and runs no subject
check.
"""

import pytest

from accounts.models.audit_log import AuditLog
from agentcc.models import AgentccAPIKey
from agentcc.services import deployment_grants
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    _env,
    _grant_model,
    _mint,
    _parent,
    _url,
    gateway,
    urlpatterns,
    world,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

LIFECYCLE = ("deployment_superseded", "deployment_stopped", "deployment_start_discarded")
SUBJECTLESS = ("grant_rejected", "uncertain_orphan")
REASONS = (*LIFECYCLE, *SUBJECTLESS)


def _revoke(ee, parent, grant_id, body=None, **extra):
    return ee.delete(_url(parent, grant_id), body, format="json", **extra)


def _live(grant_id):
    grant = _grant_model().objects.get(pk=grant_id)
    return grant.revoked_at is None and grant.api_key.status == AgentccAPIKey.ACTIVE


def test_the_reasons_are_exactly_these_five():
    assert tuple(deployment_grants.EE_REVOKE_REASONS) == REASONS
    assert set(deployment_grants.LIFECYCLE_REASONS) == set(LIFECYCLE)


@pytest.mark.parametrize("reason", LIFECYCLE)
def test_a_lifecycle_reason_with_the_stored_subject_revokes(world, gateway, reason):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1", revision=3).json()["result"]
    response = _revoke(
        ee, parent, made["grant_id"], {"reason": reason, "deployment": "dep-1", "revision": 3}
    )
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["revoked"] is True and result["revoked_reason"] == reason
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert grant.revoked_reason == reason and grant.revoked_at is not None
    assert grant.api_key.status == AgentccAPIKey.REVOKED
    assert grant.api_key.gateway_key_id in gateway.revoked


@pytest.mark.parametrize("reason", LIFECYCLE)
def test_a_lifecycle_reason_without_a_revision_revokes_a_grant_with_none(
    world, gateway, reason
):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    response = _revoke(ee, parent, made["grant_id"], {"reason": reason, "deployment": "dep-1"})
    assert response.status_code == 200, response.json()
    assert not _live(made["grant_id"])


def test_deployment_stopped_with_another_deployment_is_409_and_keeps_the_grant(
    world, gateway
):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1", revision=3).json()["result"]
    for body in (
        {"reason": "deployment_stopped", "deployment": "dep-2", "revision": 3},
        {"reason": "deployment_stopped", "deployment": "dep-1", "revision": 4},
        {"reason": "deployment_superseded", "deployment": "dep-2", "revision": 3},
        {"reason": "deployment_start_discarded", "deployment": "DEP-1", "revision": 3},
    ):
        response = _revoke(ee, parent, made["grant_id"], body)
        assert response.status_code == 409, (body, response.json())
        assert response.json()["code"] == "subject_mismatch"
        assert "sk-agentcc-" not in response.content.decode()
        assert _live(made["grant_id"]), body
    assert gateway.revoked == []
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert grant.revoked_reason is None


def test_a_revision_sent_for_a_grant_that_has_none_is_a_mismatch(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    response = _revoke(
        ee, parent, made["grant_id"],
        {"reason": "deployment_stopped", "deployment": "dep-1", "revision": 2},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "subject_mismatch"
    assert _live(made["grant_id"])


@pytest.mark.parametrize("reason", LIFECYCLE)
def test_a_lifecycle_reason_must_carry_its_subject(world, reason):
    org, owner, workspace, ee, parent = world
    with_revision = _mint(ee, parent, deployment="dep-1", revision=2).json()["result"]
    for body in ({"reason": reason}, {"reason": reason, "deployment": ""},
                 {"reason": reason, "deployment": "bad dep!"}):
        response = _revoke(ee, parent, with_revision["grant_id"], body)
        assert response.status_code == 400, (body, response.json())
        assert response.json()["code"] == "subject_invalid"
    # The deployment alone is not enough when the grant has a revision.
    response = _revoke(ee, parent, with_revision["grant_id"], {"reason": reason, "deployment": "dep-1"})
    assert response.status_code == 400
    assert response.json()["code"] == "subject_invalid"
    assert _live(with_revision["grant_id"])


@pytest.mark.parametrize("reason", SUBJECTLESS)
def test_a_subjectless_reason_revokes_whatever_the_stored_subject_is(
    world, gateway, reason
):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="some-deployment-EE-never-heard-of", revision=9).json()["result"]
    response = _revoke(ee, parent, made["grant_id"], {"reason": reason})
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["revoked_reason"] == reason
    assert not _live(made["grant_id"])
    assert _grant_model().objects.get(pk=made["grant_id"]).revoked_reason == reason


@pytest.mark.parametrize("reason", SUBJECTLESS)
@pytest.mark.parametrize(
    "subject",
    [{"deployment": "dep-1"}, {"revision": 3}, {"deployment": "dep-1", "revision": 3},
     {"deployment": None}, {"revision": None}],
)
def test_a_subject_sent_with_a_subjectless_reason_is_400(world, reason, subject):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1", revision=3).json()["result"]
    response = _revoke(ee, parent, made["grant_id"], {"reason": reason, **subject})
    assert response.status_code == 400, response.json()
    assert response.json()["code"] == "invalid"
    assert _live(made["grant_id"])


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        [],
        "grant_rejected",
        {"reason": None},
        {"reason": ""},
        {"reason": "because"},
        {"reason": "parent_revoked"},  # the internal reason is never accepted
        {"reason": ["grant_rejected"]},
        {"reason": "grant_rejected", "note": "x"},
        {"reasons": "grant_rejected"},
    ],
)
def test_a_missing_or_unknown_reason_or_field_is_400(world, gateway, body):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    response = _revoke(ee, parent, made["grant_id"], body)
    assert response.status_code == 400, (body, response.json())
    assert response.json()["code"] == "invalid"
    assert _live(made["grant_id"])
    assert gateway.revoked == []


def test_a_bad_reason_names_the_reason_field(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    response = _revoke(ee, parent, made["grant_id"], {"reason": "because"})
    assert "reason" in response.json()["details"]


def test_an_agent_key_id_on_the_grant_path_is_404(world, gateway):
    org, owner, workspace, ee, parent = world
    other = _parent(org, workspace, owner)
    made = _mint(ee, parent).json()["result"]
    for not_a_grant in (
        parent.gateway_key_id,  # a workspace agent key, by its key_ id
        str(parent.id),  # the same key, by its UUID
        str(other.id),
        other.gateway_key_id,
    ):
        for reason in REASONS:
            body = {"reason": reason}
            if reason in LIFECYCLE:
                body["deployment"] = "dep-1"
            response = _revoke(ee, parent, not_a_grant, body)
            assert response.status_code == 404, (not_a_grant, reason, response.json())
    parent.refresh_from_db(), other.refresh_from_db()
    assert parent.status == other.status == AgentccAPIKey.ACTIVE
    assert _live(made["grant_id"])
    assert gateway.revoked == []


def test_a_repeat_answers_200_with_the_stored_reason_and_checks_no_subject(
    world, gateway
):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1", revision=1).json()["result"]
    first = _revoke(ee, parent, made["grant_id"], {"reason": "grant_rejected"})
    assert first.status_code == 200
    again = _revoke(
        ee, parent, made["grant_id"],
        {"reason": "deployment_stopped", "deployment": "another", "revision": 99},
    )
    assert again.status_code == 200, again.json()
    assert again.json()["result"]["revoked_reason"] == "grant_rejected"
    third = _revoke(ee, parent, made["grant_id"], {"reason": "uncertain_orphan"})
    assert third.json()["result"]["revoked_reason"] == "grant_rejected"
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert grant.revoked_reason == "grant_rejected"
    # A repeat still needs a valid reason.
    assert _revoke(ee, parent, made["grant_id"], {"reason": "because"}).status_code == 400


def test_the_reason_is_in_the_audit_entry_and_the_list(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    live_item = ee.get(_url(parent)).json()["result"]["grants"][0]
    assert live_item["revoked_reason"] is None
    _revoke(ee, parent, made["grant_id"], {"reason": "deployment_stopped", "deployment": "dep-1"})
    item = ee.get(_url(parent)).json()["result"]["grants"][0]
    assert item["revoked_at"] is not None
    assert item["revoked_reason"] == "deployment_stopped"
    row = AuditLog.objects.get(organization=org, action="agentcc.ee_deployment_grant.revoked")
    assert row.metadata["reason"] == "deployment_stopped"
    assert row.metadata["actor"] == "omega-ee"


def test_a_cascade_records_an_internal_reason_ee_never_sends(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    response = ee.post(
        f"/agentcc/mcp/service/agent-keys/{parent.gateway_key_id}/revoke/", {}, format="json"
    )
    assert response.status_code == 200
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert grant.revoked_reason == "parent_revoked"
    assert grant.revoked_reason not in REASONS
    item = ee.get(_url(parent)).json()["result"]["grants"][0]
    assert item["revoked_reason"] == "parent_revoked"
    # A repeat from EE after the cascade is 200 with the stored reason.
    again = _revoke(ee, parent, made["grant_id"], {"reason": "grant_rejected"})
    assert again.status_code == 200
    assert again.json()["result"]["revoked_reason"] == "parent_revoked"


def test_other_cascades_record_their_own_internal_reasons(world, gateway):
    from agentcc.services import mcp_service_provisioning as provisioning

    org, owner, workspace, ee, parent = world
    by_credential = _mint(ee, parent, deployment="dep-1").json()["result"]
    provisioning.revoke_credential(org, owner)
    grant = _grant_model().objects.get(pk=by_credential["grant_id"])
    assert grant.revoked_reason == "credential_revoked"

    from agentcc.tests.test_deployment_grants import _org, _workspace  # noqa: F401

    org2, owner2, ws2 = _org("Second org")
    from agentcc.tests.test_deployment_grants import _ee

    ee2, _ = _ee(org2, owner2)
    parent2 = _parent(org2, ws2, owner2)
    by_workspace = _mint(ee2, parent2, deployment="dep-2").json()["result"]
    ws2.is_active = False
    ws2.save()
    assert _grant_model().objects.get(pk=by_workspace["grant_id"]).revoked_reason == (
        "workspace_inactive"
    )
