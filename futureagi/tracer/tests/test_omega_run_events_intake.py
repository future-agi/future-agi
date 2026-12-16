# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""``POST /tracer/omega/deployments/<id>/run-events/``: the B8 run-notice intake.

The caller must own the deployment's Observe link; the raw notice is checked in the contract's order and queued as
``deployment.run.completed`` / ``deployment.run.failed``. Organization, workspace and project come only from the
link. A URL inside the notice is never requested.
"""

import json
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from structlog.testing import capture_logs

from accounts.authentication import APIKeyAuthentication
from model_hub.models.ai_model import AIModel
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.omega_deployment_link import OmegaDeploymentObserveLink
from tracer.models.project import Project

# Fixtures shared with the Observe link tests.
from tracer.tests.omega_deployments.conftest import (  # noqa: F401
    deployments_admitted,
    new_deployment_id,
    other_org,
    other_org_client,
    second_workspace,
    second_workspace_client,
)
from tracer.views import omega_run_events
from tracer.views.omega_run_events import OmegaRunEventsView
from webhooks import publish as webhooks_publish
from webhooks.models import Delivery, Endpoint, Event, Subscription
from webhooks.store import OrmStore
from webhooks.tests.factories import make_endpoint, use_test_keys

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

URL = "/tracer/omega/deployments/{}/run-events/"
CONF = Path(__file__).resolve().parents[2] / "webhooks" / "core" / "conformance" / "b8"
NAME_HEADER = "my-agent"


def uuid7() -> str:
    ms = int(time.time() * 1000)
    rand = int.from_bytes(os.urandom(10), "big")
    value = (
        (ms << 80)
        | (0x7 << 76)
        | (((rand >> 62) & 0xFFF) << 64)
        | (0b10 << 62)
        | (rand & ((1 << 62) - 1))
    )
    h = f"{value:032x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def notice(**changes) -> dict:
    doc = json.loads((CONF / "valid" / "run-completed-api-whep.json").read_bytes())
    doc["notice_id"] = uuid7()
    run_changes = changes.pop("run", {})
    doc["run"].update(run_changes)
    doc.update(changes)
    return doc


def raw(doc: dict) -> bytes:
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@pytest.fixture
def project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"deploy/{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def deployment_id(organization, workspace, project, user):
    dep = new_deployment_id()
    OmegaDeploymentObserveLink.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        kind="deployment",
        ee_deployment_id=dep,
        deployment_name=NAME_HEADER,
        project=project,
        created_by=user,
    )
    return dep


@pytest.fixture
def endpoint(organization, monkeypatch):
    use_test_keys(monkeypatch)
    return make_endpoint(organization, event_types=("deployment.run.*",))


def send(client, dep, body, doc=None, **headers):
    """POST ``body`` bytes with the headers EE sends; ``headers`` override or (None) drop them."""
    sent = {
        "HTTP_IDEMPOTENCY_KEY": doc["notice_id"] if doc else uuid7(),
        "HTTP_X_OMEGA_DEPLOYMENT_NAME": NAME_HEADER,
        "HTTP_X_OMEGA_DEPLOYMENT_URL": "-",
    }
    sent.update(headers)
    sent = {k: v for k, v in sent.items() if v is not None}
    return client.post(
        URL.format(dep), data=body, content_type="application/json", **sent
    )


def events(organization):
    return Event.objects.filter(organization=organization, producer="omega.run-events")


class TestAccepted:
    def test_valid_notice_is_queued_as_run_event(
        self, auth_client, organization, workspace, project, deployment_id, endpoint
    ):
        doc = notice()
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202, response.content
        body = response.json()
        assert set(body) == {"event_id", "duplicate", "webhook"}
        assert body["duplicate"] is False
        assert body["webhook"] == "targeted"
        row = events(organization).get()
        assert row.id == body["event_id"]
        assert row.source_key == f"b8:{deployment_id}:{doc['notice_id']}"
        assert row.type == "deployment.run.completed"
        assert (row.workspace_id, row.subject_kind, row.subject_id) == (
            workspace.id,
            "deployment",
            deployment_id,
        )
        data = row.data
        assert data["deployment"]["id"] == deployment_id
        assert data["deployment"]["name"] == NAME_HEADER
        assert data["run"]["id"] == doc["run"]["id"]
        assert data["run"]["verified_by_trace"] is False
        assert data["cost"] is None
        assert data["usage"]["source"] == "runtime"
        assert data["trace"] == {
            "id": doc["run"]["trace_id"],
            "project_id": str(project.id),
        }
        assert row.organization_id == organization.id
        # The delivered body wraps the stored data in the envelope, once.
        from webhooks.core.payloads import variant_body

        sent = json.loads(
            variant_body(
                event_id=row.id,
                type_=row.type,
                timestamp="2026-10-22T10:20:07.950Z",
                organization_id=str(row.organization_id),
                workspace_id=str(row.workspace_id),
                data=row.data,
                builder_input=row.builder_input,
                variant={"payload_mode": "thin", "include_people_names": True},
            )
        )
        assert sent["type"] == "deployment.run.completed"
        assert sent["data"]["deployment"]["id"] == deployment_id
        assert sent["data"]["run"]["id"] == doc["run"]["id"]

    def test_failed_notice_type(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice(
            event="run.failed",
            run={
                "status": "failed",
                "error": {"type": "ModelError", "code": "model_error"},
            },
        )
        assert send(auth_client, deployment_id, raw(doc), doc).status_code == 202
        assert events(organization).get().type == "deployment.run.failed"

    def test_same_bytes_again_is_a_duplicate(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        first = send(auth_client, deployment_id, raw(doc), doc).json()
        again = send(auth_client, deployment_id, raw(doc), doc)
        assert again.status_code == 202
        assert again.json()["duplicate"] is True
        assert again.json()["event_id"] == first["event_id"]
        assert events(organization).count() == 1

    def test_different_bytes_same_key_conflict(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        send(auth_client, deployment_id, raw(doc), doc)
        other = {**doc, "run": {**doc["run"], "supersteps": 99}}
        response = send(auth_client, deployment_id, raw(other), other)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "notice_conflict"
        assert events(organization).get().data["run"]["supersteps"] == 9

    def test_old_notice_is_still_accepted(self, auth_client, deployment_id, endpoint):
        doc = notice(
            run={
                "created_at": "2020-01-01T00:00:00.000Z",
                "started_at": "2020-01-01T00:00:01.000Z",
                "ended_at": "2020-01-01T00:00:02.000Z",
            }
        )
        assert send(auth_client, deployment_id, raw(doc), doc).status_code == 202


class TestWebhookWord:
    def test_no_endpoint_is_none_and_no_row(
        self, auth_client, organization, deployment_id
    ):
        doc = notice()
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202
        assert response.json()["webhook"] == "none"
        assert events(organization).count() == 0

    def test_endpoint_without_subscription_is_unmatched(
        self, auth_client, organization, deployment_id, monkeypatch
    ):
        use_test_keys(monkeypatch)
        make_endpoint(organization, event_types=("prompt.*",))
        doc = notice()
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.json()["webhook"] == "unmatched"
        assert events(organization).count() == 1

    def test_subscribed_endpoint_is_targeted(
        self, auth_client, deployment_id, endpoint
    ):
        doc = notice()
        assert (
            send(auth_client, deployment_id, raw(doc), doc).json()["webhook"]
            == "targeted"
        )

    def test_subscribed_github_dispatch_endpoint_is_not_counted(
        self, auth_client, organization, deployment_id, keys
    ):
        """Fan-out delivers only to HTTP endpoints, so a GitHub dispatch endpoint's subscription matches nothing."""
        dispatch = make_endpoint(
            organization, event_types=("deployment.run.*",), kind="github_dispatch"
        )
        doc = notice(run={"webhook": None})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202, response.content
        assert response.json()["webhook"] == "unmatched"
        row = events(organization).get()
        fan_out_now()
        row.refresh_from_db()
        assert row.fanout_state == "done"
        assert not Delivery.objects.filter(endpoint=dispatch).exists()


class TestOwnership:
    def test_unowned_deployment_is_404_and_body_never_read(
        self, auth_client, organization, other_org_client, deployment_id
    ):
        with patch.object(omega_run_events, "read_body") as read_body:
            response = send(other_org_client, deployment_id, b"{not json at all")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
        read_body.assert_not_called()
        assert events(organization).count() == 0

    def test_unknown_deployment_is_404(self, auth_client):
        with patch.object(omega_run_events, "read_body") as read_body:
            response = send(auth_client, new_deployment_id(), b"{}")
        assert response.status_code == 404
        read_body.assert_not_called()

    def test_other_workspace_is_404(self, second_workspace_client, deployment_id):
        with patch.object(omega_run_events, "read_body") as read_body:
            response = send(second_workspace_client, deployment_id, b"{}")
        assert response.status_code == 404
        read_body.assert_not_called()

    def test_removed_link_is_404(self, auth_client, deployment_id):
        OmegaDeploymentObserveLink.no_workspace_objects.filter(
            ee_deployment_id=deployment_id
        ).update(deleted=True)
        assert send(auth_client, deployment_id, b"{}").status_code == 404

    def test_organization_comes_from_the_link_not_the_notice(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        doc["organization_id"] = str(uuid.uuid4())
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "identity_not_allowed"
        assert events(organization).count() == 0

    def test_rollout_wall_hides_the_route(
        self, auth_client, organization, deployment_id
    ):
        from omega_rollout.models import ProductAccess

        ProductAccess.objects.filter(organization=organization).delete()
        response = send(auth_client, deployment_id, b"{}")
        assert response.status_code == 404
        assert response.json()["code"] == "product_not_admitted"
        assert events(organization).count() == 0

    def test_anonymous_is_refused(self, api_client, deployment_id):
        response = send(api_client, deployment_id, b"{}")
        assert response.status_code in (401, 403)


class TestHeaders:
    @pytest.mark.parametrize(
        "header,attr",
        [
            ("HTTP_X_FI_EXPECTED_ORGANIZATION_ID", "organization_id"),
            ("HTTP_X_FI_EXPECTED_WORKSPACE_ID", "workspace_id"),
            ("HTTP_X_FI_EXPECTED_PROJECT_ID", "project_id"),
        ],
    )
    def test_expected_identity_mismatch_is_409_and_writes_nothing(
        self, auth_client, organization, deployment_id, endpoint, header, attr
    ):
        doc = notice()
        response = send(
            auth_client, deployment_id, raw(doc), doc, **{header: str(uuid.uuid4())}
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "identity_mismatch"
        assert events(organization).count() == 0

    def test_expected_identity_match_is_accepted(
        self, auth_client, organization, workspace, project, deployment_id, endpoint
    ):
        doc = notice()
        response = send(
            auth_client,
            deployment_id,
            raw(doc),
            doc,
            HTTP_X_FI_EXPECTED_ORGANIZATION_ID=str(organization.id),
            HTTP_X_FI_EXPECTED_WORKSPACE_ID=str(workspace.id).upper(),
            HTTP_X_FI_EXPECTED_PROJECT_ID=str(project.id),
        )
        assert response.status_code == 202, response.content

    @pytest.mark.parametrize(
        "key",
        [None, "not-a-uuid", str(uuid.uuid4()), uuid7().upper()],
        # Stable ids: xdist workers must collect the same test names.
        ids=["missing", "not-a-uuid", "v4", "uppercase-v7"],
    )
    def test_idempotency_key_must_be_a_v7_uuid(
        self, auth_client, organization, deployment_id, endpoint, key
    ):
        doc = notice()
        response = send(
            auth_client, deployment_id, raw(doc), doc, HTTP_IDEMPOTENCY_KEY=key
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_header"
        assert response.json()["error"]["field"] == "Idempotency-Key"
        assert events(organization).count() == 0

    def test_idempotency_key_must_equal_notice_id(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        response = send(
            auth_client, deployment_id, raw(doc), doc, HTTP_IDEMPOTENCY_KEY=uuid7()
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_field"
        assert response.json()["error"]["field"] == "notice_id"
        assert events(organization).count() == 0

    def test_deployment_id_header_must_equal_path(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        response = send(
            auth_client,
            deployment_id,
            raw(doc),
            doc,
            HTTP_X_OMEGA_DEPLOYMENT_ID="dep-0000000000000000",
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_header"
        assert response.json()["error"]["field"] == "X-Omega-Deployment-Id"
        assert events(organization).count() == 0

    def test_deployment_id_header_equal_to_path_is_accepted(
        self, auth_client, deployment_id, endpoint
    ):
        doc = notice()
        response = send(
            auth_client,
            deployment_id,
            raw(doc),
            doc,
            HTTP_X_OMEGA_DEPLOYMENT_ID=deployment_id,
        )
        assert response.status_code == 202

    def test_deployment_name_is_percent_decoded(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        send(
            auth_client,
            deployment_id,
            raw(doc),
            doc,
            HTTP_X_OMEGA_DEPLOYMENT_NAME="caf%C3%A9",
        )
        assert events(organization).get().data["deployment"]["name"] == "café"

    @pytest.mark.parametrize("value", [None, "bad%FFname"])
    def test_bad_deployment_name_is_400(
        self, auth_client, organization, deployment_id, endpoint, value
    ):
        doc = notice()
        response = send(
            auth_client,
            deployment_id,
            raw(doc),
            doc,
            HTTP_X_OMEGA_DEPLOYMENT_NAME=value,
        )
        assert response.status_code == 400
        assert response.json()["error"]["field"] == "X-Omega-Deployment-Name"
        assert events(organization).count() == 0


class TestBody:
    def test_over_the_cap_is_413_and_not_parsed(
        self, auth_client, organization, deployment_id, endpoint
    ):
        body = b"{" + b" " * omega_run_events.MAX_NOTICE_BYTES + b"}"
        with patch.object(omega_run_events, "validate_notice") as parse:
            response = send(
                auth_client, deployment_id, body, None, HTTP_IDEMPOTENCY_KEY=uuid7()
            )
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "payload_too_large"
        parse.assert_not_called()
        assert events(organization).count() == 0

    def test_exactly_the_cap_is_parsed(self, auth_client, deployment_id, endpoint):
        doc = notice()
        body = raw(doc)
        body = body[:-1] + b" " * (omega_run_events.MAX_NOTICE_BYTES - len(body)) + b"}"
        assert len(body) == omega_run_events.MAX_NOTICE_BYTES
        assert send(auth_client, deployment_id, body, doc).status_code == 202

    def test_contract_errors_use_the_error_envelope(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice(run={"status": "failed"})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 400
        assert response.json() == {
            "error": {
                "code": "event_status_mismatch",
                "message": response.json()["error"]["message"],
                "field": "event",
            }
        }
        assert events(organization).count() == 0

    def test_unknown_protocol_is_503(self, auth_client, deployment_id, endpoint):
        doc = notice(protocol="omega-deploy-run-event/v2")
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "protocol_unsupported"


class TestNoticeUrlIsData:
    def test_metadata_url_is_never_requested(
        self, auth_client, organization, deployment_id, endpoint
    ):
        import requests
        import urllib3

        from tfc.utils import ssrf_post

        doc = notice(run={"webhook": "https://169.254.169.254/latest/meta-data/"})
        with (
            patch.object(requests.sessions.Session, "request") as req,
            patch.object(
                urllib3.connectionpool.HTTPConnectionPool, "urlopen"
            ) as urlopen,
            patch.object(ssrf_post, "safe_post") as safe_post,
        ):
            response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202, response.content
        for spy in (req, urlopen, safe_post):
            spy.assert_not_called()
        assert events(organization).count() == 1

    def test_http_metadata_url_is_refused_as_invalid(
        self, auth_client, deployment_id, endpoint
    ):
        doc = notice(run={"webhook": "http://169.254.169.254/latest/meta-data/"})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 400
        assert response.json()["error"]["field"] == "run.webhook"


class TestLogs:
    def test_logs_carry_no_body_url_or_context(
        self, auth_client, deployment_id, endpoint
    ):
        secret_url = "https://hooks.example.test/secret-path-xyz"
        doc = notice(
            run={"webhook": secret_url, "webhook_context": {"k": "context-secret-val"}}
        )
        with capture_logs() as logs:
            response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202
        mine = [e for e in logs if e["event"] == "omega_run_events_answered"]
        assert len(mine) == 1
        assert set(mine[0]) <= {
            "event",
            "log_level",
            "deployment_id",
            "notice_id",
            "event_id",
            "status",
            "code",
            "webhook",
        }
        assert (mine[0]["deployment_id"], mine[0]["notice_id"]) == (
            deployment_id,
            doc["notice_id"],
        )
        assert mine[0]["status"] == 202 and mine[0]["webhook"] == "targeted"
        dump = json.dumps(logs, default=str)
        for needle in (
            "secret-path-xyz",
            "context-secret-val",
            "run_01M5HHZX3JB8F0RFCVFWQ4MV41",
        ):
            assert needle not in dump

    def test_refusal_log_has_code_only(self, auth_client, deployment_id, endpoint):
        doc = notice(run={"status": "failed"})
        with capture_logs() as logs:
            send(auth_client, deployment_id, raw(doc), doc)
        mine = [e for e in logs if e["event"] == "omega_run_events_answered"]
        assert mine[0]["status"] == 400 and mine[0]["code"] == "event_status_mismatch"


class TestThrottle:
    def test_excess_requests_are_429(
        self, auth_client, settings, deployment_id, endpoint
    ):
        settings.TRACER_OMEGA_RUN_EVENTS_KEY_THROTTLE_RATE = "2/min"
        settings.TRACER_OMEGA_RUN_EVENTS_ORG_THROTTLE_RATE = "2/min"
        codes = []
        for _ in range(4):
            doc = notice()
            codes.append(send(auth_client, deployment_id, raw(doc), doc).status_code)
        assert codes[:2] == [202, 202]
        assert 429 in codes[2:]


class TestViewerKey:
    def test_a_workspace_viewer_is_refused_before_the_view(self, monkeypatch):
        """Writes follow the app's rule: the API-key auth class refuses a viewer's POST (403), as it does on the
        observe route; ``force_authenticate`` skips that check, so it is exercised through the class itself."""
        from accounts.models.organization import Organization
        from accounts.models.user import User
        from accounts.models.workspace import Workspace

        path = "/tracer/omega/deployments/dep-0123456789abcdef/run-events/"
        organization = Organization(id=uuid.UUID(int=901))
        workspace = Workspace(id=uuid.UUID(int=902), organization=organization)
        person = User(id=uuid.UUID(int=903), organization=organization, is_active=True)
        monkeypatch.setattr(person, "can_access_workspace", Mock(return_value=True))
        monkeypatch.setattr(
            person, "get_workspace_role", lambda _: OrganizationRoles.WORKSPACE_VIEWER
        )
        auth = APIKeyAuthentication()
        monkeypatch.setattr(auth, "_resolve_organization", lambda *_: organization)
        monkeypatch.setattr(auth, "_get_requested_workspace", lambda *_: workspace)
        monkeypatch.setattr(
            "accounts.authentication.decode_token",
            lambda _: (person, "fixture-token", None),
        )
        raw_request = APIRequestFactory().post(
            path,
            b"{}",
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer offline-fixture",
        )
        raw_request.resolver_match = resolve(
            path.removeprefix("/tracer"), urlconf="tracer.urls"
        )
        assert raw_request.resolver_match.func.view_class is OmegaRunEventsView
        clear_workspace_context()
        with pytest.raises(PermissionDenied, match="Write access denied"):
            auth.authenticate(Request(raw_request))


def test_telemetry_never_buffers_the_notice_body():
    """The OTel middleware reads ``request.body`` for any path not on this list, before auth and
    before the link check, and puts it on a span; a notice holds the customer's webhook URL."""
    from tfc.telemetry.middleware import SENSITIVE_BODY_PATH_PREFIXES

    assert URL.format("dep-0123456789abcdef").startswith(SENSITIVE_BODY_PATH_PREFIXES)


@pytest.fixture
def keys(monkeypatch):
    use_test_keys(monkeypatch)


@pytest.fixture
def bystander(organization, keys):
    """A live endpoint that takes nothing of this event: the event is stored and the word is ``unmatched``."""
    return make_endpoint(organization, event_types=("prompt.*",))


def fan_out_now():
    OrmStore().fan_out(int(time.time() * 1000), 100)


def answer_without_event_id(response) -> tuple:
    """Status, body and body bytes with the generated event id taken out."""
    # A copy: the test client caches response.json(), and later asserts read it.
    body = dict(response.json())
    event_id = body.pop("event_id")
    return (
        response.status_code,
        body,
        response.content.replace(event_id.encode(), b""),
    )


class TestRunTargeting:
    """``run.webhook`` = ``whep_...`` names an endpoint of the link's organization and fan-out scope that an admin
    opted in; anything else is ignored with the same answer as no webhook at all."""

    def _aimed_and_plain(self, client, dep, target):
        aimed = notice(run={"webhook": target})
        plain = notice(run={"webhook": None})
        return (
            send(client, dep, raw(aimed), aimed),
            send(client, dep, raw(plain), plain),
        )

    def _assert_ignored(self, organization, aimed, plain, target):
        assert aimed.status_code == 202, aimed.content
        assert answer_without_event_id(aimed) == answer_without_event_id(plain)
        assert aimed.json()["webhook"] == "unmatched"
        row = events(organization).get(id=aimed.json()["event_id"])
        assert row.targeted_endpoint_id is None
        fan_out_now()
        row.refresh_from_db()
        assert row.fanout_state == "done"
        assert not Delivery.objects.filter(event_id=row.id, endpoint=target).exists()

    def test_another_orgs_endpoint_is_ignored_like_no_webhook(
        self,
        auth_client,
        organization,
        deployment_id,
        bystander,
        other_org,  # noqa: F811
    ):
        foreign = make_endpoint(
            other_org[0],
            event_types=("deployment.run.*",),
            accepts_run_targeting=True,
        )
        aimed, plain = self._aimed_and_plain(auth_client, deployment_id, foreign.id)
        self._assert_ignored(organization, aimed, plain, foreign)
        assert not Delivery.objects.filter(endpoint=foreign).exists()

    def test_endpoint_of_another_workspace_is_ignored_like_no_webhook(
        self,
        auth_client,
        organization,
        deployment_id,
        bystander,
        second_workspace,  # noqa: F811
    ):
        elsewhere = make_endpoint(
            organization, second_workspace, event_types=(), accepts_run_targeting=True
        )
        aimed, plain = self._aimed_and_plain(auth_client, deployment_id, elsewhere.id)
        self._assert_ignored(organization, aimed, plain, elsewhere)

    def test_endpoint_not_opted_in_is_ignored(
        self, auth_client, organization, workspace, deployment_id, bystander
    ):
        not_opted = make_endpoint(organization, workspace, event_types=())
        aimed, plain = self._aimed_and_plain(auth_client, deployment_id, not_opted.id)
        self._assert_ignored(organization, aimed, plain, not_opted)

    @pytest.mark.parametrize("fields", [{"deleted": True}, {"kind": "cli_listen"}])
    def test_deleted_or_listen_endpoint_is_ignored(
        self, auth_client, organization, workspace, deployment_id, bystander, fields
    ):
        target = make_endpoint(
            organization,
            workspace,
            event_types=(),
            accepts_run_targeting=True,
            **fields,
        )
        aimed, plain = self._aimed_and_plain(auth_client, deployment_id, target.id)
        self._assert_ignored(organization, aimed, plain, target)

    def test_github_dispatch_endpoint_is_ignored_like_no_webhook(
        self, auth_client, organization, workspace, deployment_id, bystander
    ):
        """Fan-out delivers only to HTTP endpoints, so an opted-in GitHub dispatch endpoint is never a target."""
        target = make_endpoint(
            organization,
            workspace,
            event_types=(),
            accepts_run_targeting=True,
            kind="github_dispatch",
        )
        aimed, plain = self._aimed_and_plain(auth_client, deployment_id, target.id)
        self._assert_ignored(organization, aimed, plain, target)

    @pytest.mark.parametrize("org_wide", [False, True])
    def test_opted_in_endpoint_without_subscription_gets_one_delivery(
        self, auth_client, organization, workspace, deployment_id, keys, org_wide
    ):
        target = make_endpoint(
            organization,
            None if org_wide else workspace,
            event_types=(),
            accepts_run_targeting=True,
        )
        doc = notice(run={"webhook": target.id})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202, response.content
        assert response.json()["webhook"] == "targeted"
        row = events(organization).get()
        assert row.targeted_endpoint_id == target.id
        fan_out_now()
        row.refresh_from_db()
        assert row.fanout_state == "done"
        rows = Delivery.objects.filter(event_id=row.id)
        assert list(rows.values_list("endpoint_id", "targeted")) == [(target.id, True)]

    def test_opted_in_endpoint_that_also_subscribes_gets_one_delivery(
        self, auth_client, organization, workspace, deployment_id, keys
    ):
        target = make_endpoint(
            organization,
            workspace,
            event_types=("deployment.run.*",),
            accepts_run_targeting=True,
        )
        doc = notice(run={"webhook": target.id})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 202, response.content
        assert response.json()["webhook"] == "targeted"
        row = events(organization).get()
        fan_out_now()
        row.refresh_from_db()
        assert row.fanout_state == "done"
        assert Delivery.objects.filter(event_id=row.id, endpoint=target).count() == 1

    def test_targeting_skips_the_subscription_deployment_filter(
        self, auth_client, organization, workspace, deployment_id, keys
    ):
        target = make_endpoint(
            organization,
            workspace,
            event_types=("deployment.run.*",),
            filters={"deployment_ids": ["dep-0000000000000000"]},
            accepts_run_targeting=True,
        )
        doc = notice(run={"webhook": target.id})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.json()["webhook"] == "targeted"
        row = events(organization).get()
        fan_out_now()
        rows = Delivery.objects.filter(event_id=row.id)
        assert list(rows.values_list("endpoint_id", "targeted")) == [(target.id, True)]


class TestDuplicateAnswer:
    """A repeated notice answers from the stored event: its target, else whether its fan-out made deliveries. Only
    while the event waits for fan-out does the answer come from today's subscriptions."""

    def _again(self, client, dep, doc, first):
        again = send(client, dep, raw(doc), doc)
        assert again.status_code == 202, again.content
        assert again.json()["duplicate"] is True
        assert again.json()["event_id"] == first.json()["event_id"]
        return again.json()["webhook"]

    @pytest.mark.parametrize("fanned_out", [False, True])
    def test_duplicate_after_the_target_was_deleted_still_answers_targeted(
        self, auth_client, organization, workspace, deployment_id, bystander, fanned_out
    ):
        target = make_endpoint(
            organization, workspace, event_types=(), accepts_run_targeting=True
        )
        doc = notice(run={"webhook": target.id})
        first = send(auth_client, deployment_id, raw(doc), doc)
        assert first.json()["webhook"] == "targeted", first.content
        if fanned_out:
            fan_out_now()
        # As the API deletes an endpoint: a soft delete with the URL shredded.
        Endpoint.objects.filter(id=target.id).update(
            deleted=True, deleted_at=timezone.now(), url_encrypted=None
        )
        assert self._again(auth_client, deployment_id, doc, first) == "targeted"

    def test_duplicate_after_a_new_subscription_still_answers_unmatched(
        self, auth_client, organization, deployment_id, bystander
    ):
        doc = notice(run={"webhook": None})
        first = send(auth_client, deployment_id, raw(doc), doc)
        assert first.json()["webhook"] == "unmatched", first.content
        fan_out_now()
        make_endpoint(organization, event_types=("deployment.run.*",))
        assert self._again(auth_client, deployment_id, doc, first) == "unmatched"

    def test_duplicate_after_the_subscription_was_removed_still_answers_targeted(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice(run={"webhook": None})
        first = send(auth_client, deployment_id, raw(doc), doc)
        assert first.json()["webhook"] == "targeted", first.content
        fan_out_now()
        assert Delivery.objects.filter(endpoint=endpoint).exists()
        Subscription.objects.filter(endpoint=endpoint).delete()
        assert self._again(auth_client, deployment_id, doc, first) == "targeted"

    def test_duplicate_before_fan_out_answers_from_todays_subscriptions(
        self, auth_client, organization, deployment_id, bystander
    ):
        doc = notice(run={"webhook": None})
        first = send(auth_client, deployment_id, raw(doc), doc)
        assert first.json()["webhook"] == "unmatched", first.content
        make_endpoint(organization, event_types=("deployment.run.*",))
        assert self._again(auth_client, deployment_id, doc, first) == "targeted"

    def test_duplicate_before_fan_out_ignores_a_target_opted_in_since(
        self, auth_client, organization, workspace, deployment_id, bystander
    ):
        """The stored event has no target, so fan-out will not target the endpoint, whatever it says now."""
        later = make_endpoint(organization, workspace, event_types=())
        doc = notice(run={"webhook": later.id})
        first = send(auth_client, deployment_id, raw(doc), doc)
        assert first.json()["webhook"] == "unmatched", first.content
        Endpoint.objects.filter(id=later.id).update(accepts_run_targeting=True)
        assert self._again(auth_client, deployment_id, doc, first) == "unmatched"


class TestNoticesTheStoreCannotHold:
    """Contract-valid notices the outbox cannot store are refused with 400, not a 500 that EE retries forever."""

    @pytest.mark.parametrize(
        "created,started,ended",
        [
            (
                "1969-12-31T23:59:58.000Z",
                "1969-12-31T23:59:59.000Z",
                "1969-12-31T23:59:59.500Z",
            ),
            (
                "1900-01-01T00:00:00.000Z",
                "1900-01-01T00:00:01.000Z",
                "1900-01-01T00:00:02.000Z",
            ),
        ],
    )
    def test_ended_before_1970_is_400(
        self,
        auth_client,
        organization,
        deployment_id,
        endpoint,
        created,
        started,
        ended,
    ):
        doc = notice(
            run={"created_at": created, "started_at": started, "ended_at": ended}
        )
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 400, response.content
        assert response.json()["error"]["code"] == "invalid_field"
        assert response.json()["error"]["field"] == "run.ended_at"
        assert events(organization).count() == 0

    def test_ended_at_the_epoch_is_accepted(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice(
            run={
                "created_at": "1970-01-01T00:00:00.000Z",
                "started_at": "1970-01-01T00:00:00.000Z",
                "ended_at": "1970-01-01T00:00:00.000Z",
            }
        )
        assert send(auth_client, deployment_id, raw(doc), doc).status_code == 202

    def _link(self, organization, workspace, project, user, length):
        dep = "dep-" + "a" * (length - 4)
        OmegaDeploymentObserveLink.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            kind="deployment",
            ee_deployment_id=dep,
            deployment_name=NAME_HEADER,
            project=project,
            created_by=user,
        )
        return dep

    def test_deployment_id_longer_than_the_subject_column_is_400(
        self, auth_client, organization, workspace, project, user, endpoint
    ):
        dep = self._link(organization, workspace, project, user, 101)
        doc = notice()
        response = send(auth_client, dep, raw(doc), doc)
        assert response.status_code == 400, response.content
        assert response.json()["error"]["code"] == "invalid_field"
        assert response.json()["error"]["field"] == "deployment_id"
        assert events(organization).count() == 0

    def test_deployment_id_of_the_column_length_is_accepted(
        self, auth_client, organization, workspace, project, user, endpoint
    ):
        dep = self._link(organization, workspace, project, user, 100)
        doc = notice()
        assert send(auth_client, dep, raw(doc), doc).status_code == 202
        assert events(organization).get().subject_id == dep

    def test_nul_in_a_context_value_is_400(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice(run={"webhook_context": {"ticket": "48\u0000213"}})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 400, response.content
        assert response.json()["error"]["code"] == "invalid_field"
        assert response.json()["error"]["field"] == "run.webhook_context"
        assert events(organization).count() == 0

    def test_nul_in_a_context_key_is_400(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice(run={"webhook_context": {"tick\u0000et": "48213"}})
        response = send(auth_client, deployment_id, raw(doc), doc)
        assert response.status_code == 400, response.content
        assert response.json()["error"]["code"] == "invalid_field"
        assert events(organization).count() == 0

    def test_nul_in_the_deployment_name_header_is_400(
        self, auth_client, organization, deployment_id, endpoint
    ):
        doc = notice()
        response = send(
            auth_client,
            deployment_id,
            raw(doc),
            doc,
            HTTP_X_OMEGA_DEPLOYMENT_NAME="my%00agent",
        )
        assert response.status_code == 400, response.content
        assert response.json()["error"]["code"] == "invalid_header"
        assert response.json()["error"]["field"] == "X-Omega-Deployment-Name"
        assert events(organization).count() == 0


class TestConcurrentDuplicate:
    def test_insert_that_loses_the_race_answers_duplicate(
        self, auth_client, organization, deployment_id, endpoint, monkeypatch
    ):
        """Two publishes of one notice: the second's existence check misses the first's row, as a concurrent
        transaction's does, so its INSERT hits the (organization, source_key) constraint. One row stays, and the
        second answer is the first event as a duplicate."""
        doc = notice()
        first = send(auth_client, deployment_id, raw(doc), doc)
        assert first.status_code == 202, first.content
        real = Event.objects
        reads = []

        class RacingEvents:
            def filter(self, **lookups):
                reads.append(lookups)
                rows = real.filter(**lookups)
                return rows.none() if len(reads) == 1 else rows

            def create(self, **fields):
                return real.create(**fields)

        monkeypatch.setattr(
            webhooks_publish, "Event", SimpleNamespace(objects=RacingEvents())
        )
        again = send(auth_client, deployment_id, raw(doc), doc)
        assert again.status_code == 202, again.content
        assert again.json()["duplicate"] is True
        assert again.json()["event_id"] == first.json()["event_id"]
        assert len(reads) == 2
        assert events(organization).count() == 1
