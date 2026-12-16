"""GET /tracer/omega/deployments/<id>/run-events/outcomes/: per-notice delivery outcomes.

Events are created here with the intake's source_key, ``b8:<deployment>:<notice>``.
"""

import hashlib
import secrets
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from tracer.models.omega_deployment_link import OmegaDeploymentObserveLink
from tracer.models.project import Project
from tracer.tests.omega_deployments.conftest import (  # noqa: F401
    client_for,
    deployments_admitted,
    new_deployment_id,
    other_org,
    other_org_client,
    second_workspace,
    second_workspace_client,
)
from tracer.views.omega_deployments import OmegaRunEventOutcomesView
from tracer.views.omega_run_events import OmegaRunEventsView
from tracer.views.public_query import PublicQueryThrottle
from webhooks.models import Attempt, Delivery, Event, Payload, Policy
from webhooks.tests.factories import make_endpoint, use_test_keys

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

URL = "/tracer/omega/deployments/{}/run-events/outcomes/"
ENDPOINT_URL = "https://hooks.acme.ai/very-private-path"
ENDPOINT_NAME = "acme-private-endpoint-name"
ERROR_TEXT = "SECRET-ERROR-TEXT-do-not-leak"


def uuid7() -> str:
    value = (int(timezone.now().timestamp() * 1000) << 80) | secrets.randbits(80)
    raw = bytearray(value.to_bytes(16, "big"))
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    use_test_keys(monkeypatch)


@pytest.fixture
def deployment(auth_client):
    deployment_id = new_deployment_id()
    response = auth_client.post(
        f"/tracer/omega/deployments/{deployment_id}/observe/",
        {"name": "support-agent"},
        format="json",
    )
    assert response.status_code == 200, response.data
    return deployment_id


@pytest.fixture
def endpoint(organization):
    return make_endpoint(
        organization,
        url=ENDPOINT_URL,
        name=ENDPOINT_NAME,
        event_types=("deployment.*",),
    )


def make_event(organization, deployment_id, notice_id=None, **fields):
    """An event as the intake stores it: in the workspace of the deployment's live link (none when unlinked)."""
    notice_id = notice_id or uuid7()
    key = f"b8:{deployment_id}:{notice_id}"
    if "workspace" not in fields and "workspace_id" not in fields:
        fields["workspace_id"] = (
            OmegaDeploymentObserveLink.no_workspace_objects.filter(
                organization=organization, ee_deployment_id=deployment_id, deleted=False
            )
            .values_list("workspace_id", flat=True)
            .first()
        )
    event = Event.objects.create(
        organization=organization,
        type="deployment.run.completed",
        occurred_at=timezone.now(),
        producer="omega",
        source_key=key,
        source_hash=hashlib.sha256(key.encode()).hexdigest(),
        data={"secret_payload": "PAYLOAD-VALUE"},
        **fields,
    )
    return notice_id, event


def make_delivery(organization, event, endpoint, attempts=(), **fields):
    payload, _ = Payload.objects.get_or_create(
        organization=organization,
        event=event,
        payload_mode="thin",
        defaults={"body": b"{}", "body_sha256": "0" * 64, "body_bytes": 2},
    )
    delivery = Delivery.objects.create(
        organization=organization,
        event=event,
        endpoint=endpoint,
        payload=payload,
        attempts_count=len(attempts),
        **fields,
    )
    for n, (outcome, status) in enumerate(attempts, start=1):
        Attempt.objects.create(
            organization=organization,
            delivery=delivery,
            n=n,
            started_at=timezone.now() - timedelta(minutes=10 - n),
            settled_at=timezone.now() - timedelta(minutes=10 - n),
            outcome=outcome,
            response_status=status,
            error_detail=ERROR_TEXT,
            staff_detail=ERROR_TEXT,
            response_body_excerpt=ERROR_TEXT,
        )
    return delivery


def get(client, deployment_id, notice_ids):
    return client.get(URL.format(deployment_id), {"notice_id": notice_ids})


def one(client, deployment_id, notice_id):
    response = get(client, deployment_id, [notice_id])
    assert response.status_code == 200, response.content
    results = response.json()["results"]
    assert len(results) == 1
    return results[0]


def test_two_endpoints_exact_fields_and_no_values(
    auth_client, organization, deployment, endpoint
):
    second = make_endpoint(organization, url="https://other.example/x", name="second")
    notice_id, event = make_event(organization, deployment)
    make_delivery(
        organization,
        event,
        endpoint,
        attempts=[("success", 200)],
        status="succeeded",
    )
    retry_at = timezone.now() + timedelta(minutes=5)
    make_delivery(
        organization,
        event,
        second,
        attempts=[("http_error", 500)],
        status="retrying",
        next_attempt_at=retry_at,
    )

    response = get(auth_client, deployment, [notice_id])

    assert response.status_code == 200
    (result,) = response.json()["results"]
    assert set(result) == {"notice_id", "event_id", "webhook", "deliveries"}
    assert result["notice_id"] == notice_id
    assert result["event_id"] == event.id
    assert result["webhook"] == "targeted"
    by_endpoint = {d["endpoint_id"]: d for d in result["deliveries"]}
    assert set(by_endpoint) == {endpoint.id, second.id}
    for d in by_endpoint.values():
        assert set(d) == {
            "endpoint_id",
            "outcome",
            "attempts",
            "last_attempt_at",
            "last_http_status",
            "last_error_class",
            "next_retry_at",
        }
    ok, retrying = by_endpoint[endpoint.id], by_endpoint[second.id]
    assert (ok["outcome"], ok["attempts"], ok["last_http_status"]) == (
        "delivered",
        1,
        200,
    )
    assert ok["last_error_class"] is None and ok["next_retry_at"] is None
    assert (retrying["outcome"], retrying["last_http_status"]) == ("retrying", 500)
    assert retrying["last_error_class"] == "http_error"
    assert retrying["next_retry_at"] is not None
    text = response.content.decode()
    for forbidden in (
        ENDPOINT_URL,
        "hooks.acme.ai",
        ENDPOINT_NAME,
        "other.example",
        "PAYLOAD-VALUE",
        ERROR_TEXT,
    ):
        assert forbidden not in text


@pytest.mark.parametrize(
    "status, final_outcome, expected",
    [
        ("succeeded", "", "delivered"),
        ("pending", "", "pending"),
        ("sending", "", "pending"),
        ("paused", "", "pending"),
        ("retrying", "", "retrying"),
        ("failed", "max_attempts", "gave_up"),
        ("failed", "max_age_exceeded", "gave_up"),
        ("failed", "not_retried_413", "failed"),
        ("failed", "endpoint_deleted", "failed"),
        ("skipped", "", "failed"),
        ("cancelled", "", "failed"),
    ],
)
def test_delivery_state_maps_to_outcome(
    auth_client, organization, deployment, endpoint, status, final_outcome, expected
):
    notice_id, event = make_event(organization, deployment)
    make_delivery(
        organization, event, endpoint, status=status, final_outcome=final_outcome
    )

    result = one(auth_client, deployment, notice_id)

    assert result["deliveries"][0]["outcome"] == expected
    if expected != "retrying":
        assert result["deliveries"][0]["next_retry_at"] is None


@pytest.mark.parametrize(
    "attempt_outcome, http_status, expected_class",
    [
        ("timeout", None, "timeout"),
        ("tls_error", None, "tls"),
        ("connect_error", None, "connect"),
        ("dns_error", None, "connect"),
        ("ssrf_blocked", None, "refused"),
        ("http_error", 500, "http_error"),
        ("rejected", 400, "http_error"),
        ("worker_lost", None, "other"),
        ("success", 200, None),
    ],
)
def test_last_error_class_is_a_fixed_enum_and_never_stored_text(
    auth_client,
    organization,
    deployment,
    endpoint,
    attempt_outcome,
    http_status,
    expected_class,
):
    notice_id, event = make_event(organization, deployment)
    make_delivery(
        organization,
        event,
        endpoint,
        attempts=[("http_error", 502), (attempt_outcome, http_status)],
        status="retrying",
        next_attempt_at=timezone.now(),
    )

    response = get(auth_client, deployment, [notice_id])

    (delivery,) = response.json()["results"][0]["deliveries"]
    assert delivery["last_error_class"] == expected_class
    assert delivery["last_http_status"] == http_status
    assert delivery["attempts"] == 2
    assert ERROR_TEXT not in response.content.decode()


def test_event_without_deliveries_is_unmatched(auth_client, organization, deployment):
    notice_id, event = make_event(organization, deployment)

    result = one(auth_client, deployment, notice_id)

    assert result["webhook"] == "unmatched"
    assert result["deliveries"] == []
    assert result["event_id"] == event.id


def test_foreign_notice_ids_are_absent_not_errors(
    auth_client,
    organization,
    deployment,
    endpoint,
    other_org,  # noqa: F811
):
    mine, event = make_event(organization, deployment)
    make_delivery(organization, event, endpoint, status="succeeded")
    elsewhere, _ = make_event(organization, new_deployment_id())
    foreign, _ = make_event(other_org[0], deployment)
    unknown = uuid7()

    response = get(auth_client, deployment, [mine, elsewhere, foreign, unknown])

    assert response.status_code == 200
    assert [r["notice_id"] for r in response.json()["results"]] == [mine]


def test_event_older_than_retention_is_absent(
    auth_client, organization, deployment, endpoint
):
    kept, kept_event = make_event(organization, deployment)
    old, old_event = make_event(organization, deployment)
    Policy.objects.create(organization=organization, log_retention_days=30)
    Event.objects.filter(id=old_event.id).update(
        created_at=timezone.now() - timedelta(days=31)
    )
    Event.objects.filter(id=kept_event.id).update(
        created_at=timezone.now() - timedelta(days=29)
    )

    response = get(auth_client, deployment, [kept, old])

    assert [r["notice_id"] for r in response.json()["results"]] == [kept]


def test_default_retention_is_ninety_days(auth_client, organization, deployment):
    kept, kept_event = make_event(organization, deployment)
    old, old_event = make_event(organization, deployment)
    Event.objects.filter(id=old_event.id).update(
        created_at=timezone.now() - timedelta(days=91)
    )
    Event.objects.filter(id=kept_event.id).update(
        created_at=timezone.now() - timedelta(days=89)
    )

    response = get(auth_client, deployment, [kept, old])

    assert [r["notice_id"] for r in response.json()["results"]] == [kept]


def test_test_event_is_absent(auth_client, organization, deployment):
    notice_id, _ = make_event(organization, deployment, is_test=True)

    response = get(auth_client, deployment, [notice_id])

    assert response.status_code == 200
    assert response.json()["results"] == []


def test_deployment_not_owned_by_caller_is_404(
    auth_client,
    second_workspace_client,  # noqa: F811
    other_org_client,  # noqa: F811
    deployment,
):
    notice = uuid7()

    assert get(second_workspace_client, deployment, [notice]).status_code == 404
    assert get(other_org_client, deployment, [notice]).status_code == 404
    assert get(auth_client, new_deployment_id(), [notice]).status_code == 404


def test_post_is_not_allowed(auth_client, deployment):
    response = auth_client.post(URL.format(deployment), {}, format="json")

    assert response.status_code == 405


@pytest.mark.parametrize(
    "ids",
    [
        [],
        [str(uuid.uuid4())],  # v4
        ["not-a-uuid"],
        ["00000000-0000-1000-8000-000000000000"],  # v1
        "fifty-one",
    ],
)
def test_invalid_notice_ids_are_400(auth_client, deployment, ids):
    if ids == "fifty-one":
        ids = [uuid7() for _ in range(51)]

    response = get(auth_client, deployment, ids)

    assert response.status_code == 400
    assert "invalid_field" in response.content.decode()


def test_wrong_variant_is_400(auth_client, deployment):
    bad = uuid7()
    bad = bad[:19] + "c" + bad[20:]  # variant bits 110

    assert get(auth_client, deployment, [bad]).status_code == 400


def test_duplicates_collapse(auth_client, organization, deployment):
    notice_id, _ = make_event(organization, deployment)

    response = get(auth_client, deployment, [notice_id, notice_id.upper()])

    assert [r["notice_id"] for r in response.json()["results"]] == [notice_id]


def test_fifty_ids_use_a_bounded_number_of_queries(
    auth_client, organization, deployment, endpoint, django_assert_max_num_queries
):
    second = make_endpoint(organization, url="https://two.example/x", name="two")
    ids = []
    for _ in range(50):
        notice_id, event = make_event(organization, deployment)
        for ep in (endpoint, second):
            make_delivery(
                organization,
                event,
                ep,
                attempts=[("http_error", 500), ("success", 200)],
                status="succeeded",
            )
        ids.append(notice_id)

    with django_assert_max_num_queries(20):
        response = get(auth_client, deployment, ids)

    assert response.status_code == 200
    assert len(response.json()["results"]) == 50


def test_relinked_deployment_cannot_read_the_old_workspace_outcomes(
    auth_client,
    organization,
    user,
    deployment,
    endpoint,
    second_workspace,  # noqa: F811
    second_workspace_client,  # noqa: F811
):
    old_notice, old_event = make_event(organization, deployment)
    make_delivery(organization, old_event, endpoint, status="succeeded")
    OmegaDeploymentObserveLink.no_workspace_objects.filter(
        ee_deployment_id=deployment, deleted=False
    ).update(deleted=True)
    project = Project.no_workspace_objects.create(
        name=f"deploy/{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=second_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    OmegaDeploymentObserveLink.no_workspace_objects.create(
        organization=organization,
        workspace=second_workspace,
        kind="deployment",
        ee_deployment_id=deployment,
        deployment_name="support-agent",
        project=project,
        created_by=user,
    )
    new_notice, new_event = make_event(organization, deployment)
    assert old_event.workspace_id != second_workspace.id
    assert new_event.workspace_id == second_workspace.id

    response = get(second_workspace_client, deployment, [old_notice, new_notice])

    assert response.status_code == 200, response.content
    assert [r["notice_id"] for r in response.json()["results"]] == [new_notice]


def test_outcome_read_has_its_own_throttle_scope():
    (read,) = OmegaRunEventOutcomesView.throttle_classes
    (intake,) = OmegaRunEventsView.throttle_classes
    assert read.scope_name == "tracer_omega_run_event_outcomes"
    assert read.scope_name not in {intake.scope_name, PublicQueryThrottle.scope_name}
    assert (read.org_rate, read.key_rate) == (intake.org_rate, intake.key_rate)


def test_outcome_reads_over_the_rate_are_429(auth_client, settings, deployment):
    settings.TRACER_OMEGA_RUN_EVENTS_KEY_THROTTLE_RATE = "2/min"
    settings.TRACER_OMEGA_RUN_EVENTS_ORG_THROTTLE_RATE = "2/min"
    codes = [get(auth_client, deployment, [uuid7()]).status_code for _ in range(4)]
    assert codes[:2] == [200, 200]
    assert 429 in codes[2:]
