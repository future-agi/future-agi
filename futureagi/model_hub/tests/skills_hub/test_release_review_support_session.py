"""Support sessions can read Skills release reviews but cannot act on them."""

from uuid import uuid4

import pytest
from django.urls import include, path

from accounts.services.sos_service import start_sos_session
from model_hub.models.skills_hub import HubSkillLabel, HubSkillLabelEvent
from model_hub.models.skills_hub_r3 import (
    HubSkillNativeEvidence,
    HubSkillReleaseDecision,
    HubSkillReleasePacket,
    HubSkillReleaseRecipient,
    HubSkillReleaseRequest,
)
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.services.skills_hub.labels import set_label
from model_hub.tests.skills_hub import test_label_rollback as rollbacks
from model_hub.tests.skills_hub.r3_l04 import conftest as native_fixtures
from model_hub.tests.skills_hub.r3_l04 import test_native_privacy as privacy
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as reviews
from tfc.tests.sign_in import SignedInClient, sign_in

actors = reviews.actors
candidate = reviews.candidate
evidence = privacy.evidence
moved = rollbacks.moved
native_configuration = native_fixtures.native_configuration
protected = rollbacks.protected
reviewer = rollbacks.reviewer
pytestmark = pytest.mark.django_db
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
REQUESTS_URL = "/model-hub/skills/release-requests/"
INBOX_URL = "/model-hub/skills/review-inbox/"
STORED = (
    HubSkillContextOperation,
    HubSkillLabel,
    HubSkillLabelEvent,
    HubSkillNativeEvidence,
    HubSkillReleaseDecision,
    HubSkillReleasePacket,
    HubSkillReleaseRecipient,
    HubSkillReleaseRequest,
)


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.SKILLS_CONTEXT_CONSUMPTION_ENABLED = True
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture
def person(user, workspace):
    """The person's own sign-in."""
    return sign_in(user, workspace=workspace)


@pytest.fixture
def support(user, workspace):
    """A session support started for the same person."""
    access = start_sos_session(user, source="skills-release-review-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )
    return client


@pytest.fixture
def assigned(actors, candidate, hub_skill):
    """A colleague's pending request, its packet, and the person as reviewer."""
    person, colleague = actors
    review = reviews.preview(colleague, hub_skill, candidate[1])
    return reviews.submit(colleague, person, review), review


def stored_rows():
    return {
        model.__name__: list(model.objects.order_by("pk").values()) for model in STORED
    }


def result(response, status=200):
    assert response.status_code == status, response.data
    return response.data["result"]


def assert_only_person_can_send(support, person, url, body, *, status=200, key=None):
    """The same body is refused for support, then accepted from the person."""
    key = str(key or uuid4())
    initial_rows = stored_rows()
    refused = support.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert refused.status_code == 403, refused.data
    assert refused.data["code"] == "support_session"
    assert stored_rows() == initial_rows

    accepted = person.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert accepted.status_code == status, accepted.data
    assert stored_rows() != initial_rows
    return accepted


def test_support_session_can_compute_but_not_submit_a_release_request(
    support, person, actors, candidate, hub_skill
):
    selection = {
        "resource_id": str(hub_skill.pk),
        "kind": "skill",
        "candidate_version_id": str(candidate[1].pk),
        "label": "production",
    }
    initial_rows = stored_rows()
    preview = result(support.post(f"{REQUESTS_URL}preview/", selection, format="json"))
    inspected = result(
        support.post(
            f"{REQUESTS_URL}inspection/",
            {**selection, "expected_fingerprint": preview["fingerprint"]},
            format="json",
        )
    )
    assert inspected["fingerprint"] == preview["fingerprint"]
    assert stored_rows() == initial_rows

    body = {
        "packet": preview["packet"],
        "expected_fingerprint": preview["fingerprint"],
        "recipient_ids": [str(actors[1].user_id)],
    }
    sent = assert_only_person_can_send(support, person, REQUESTS_URL, body, status=201)
    assert result(sent, 201)["status"] == "pending"


def test_support_session_can_read_release_reviews(
    support, assigned, candidate, hub_skill
):
    request, review = assigned
    inbox = result(support.get(INBOX_URL))
    assert [row["id"] for row in inbox["results"]] == [request["id"]]
    detail = result(support.get(f"{REQUESTS_URL}{request['id']}/"))
    assert detail["fingerprint"] == review["fingerprint"]
    assert result(support.get(REQUESTS_URL))["count"] == 0
    options = {
        "resource_id": str(hub_skill.pk),
        "kind": "skill",
        "candidate_version_id": str(candidate[1].pk),
    }
    assert result(support.get(f"{REQUESTS_URL}options/", options))["recipients"]


def test_support_session_cannot_mark_a_review_seen(support, person, assigned):
    request, _ = assigned
    url = f"{INBOX_URL}{request['id']}/seen/"
    body = {"revision": request["revision"]}
    assert_only_person_can_send(support, person, url, body, status=204)
    assert result(support.get(INBOX_URL))["unread_count"] == 0


@pytest.mark.parametrize(
    ("decision", "status"),
    [("approve", "approved"), ("request_changes", "changes_requested")],
)
def test_support_session_cannot_decide_a_release_request(
    support, person, assigned, decision, status
):
    request, review = assigned
    url = f"{REQUESTS_URL}{request['id']}/decisions/"
    body = {
        "revision": request["revision"],
        "expected_fingerprint": review["fingerprint"],
        "decision": decision,
        "comment": "Read every changed file.",
    }
    decided = assert_only_person_can_send(support, person, url, body)
    assert result(decided)["status"] == status


def test_support_session_cannot_execute_an_approved_release(
    support, person, actors, assigned, candidate, hub_skill
):
    request, review = assigned
    reviews.approve(actors[0], request, review)
    url = f"{REQUESTS_URL}{request['id']}/"
    body = {
        "revision": request["revision"],
        "expected_fingerprint": review["fingerprint"],
    }
    executed = assert_only_person_can_send(support, person, f"{url}execute/", body)
    assert rollbacks.pointer(hub_skill) == candidate[1].number
    assert result(support.get(f"{url}receipt/")) == result(executed)


def test_support_session_cannot_renew_a_stale_review(
    support, person, assigned, candidate, hub_skill, hub_actor
):
    request, _ = assigned
    # Another label's move changes the release revision the packet was built on.
    set_label(
        skill=hub_skill,
        actor=hub_actor,
        name="staging",
        version_number=candidate[0].number,
    )
    url = f"{REQUESTS_URL}{request['id']}/renewal/"
    renewal = result(support.get(url))
    body = {
        "revision": renewal["revision"],
        "expected_fingerprint": renewal["fingerprint"],
    }
    renewed = assert_only_person_can_send(support, person, url, body)
    assert result(renewed)["revision"] == request["revision"] + 1


def test_support_session_cannot_share_native_evidence(support, person, evidence):
    url = f"{REQUESTS_URL}native-evidence/{evidence.pk}/share/"
    body = {"acknowledge_snapshot_sharing": True}
    shared = assert_only_person_can_send(support, person, url, body)
    assert result(shared)["visibility"] == "workspace"


def test_support_session_cannot_roll_back_a_label(support, person, moved):
    skill, first, _, event = moved
    url = rollbacks.url(skill)
    preview = result(support.get(url, {"event_id": str(event.pk)}))
    assert preview["path"] == "label_move"
    key = uuid4()
    body = rollbacks.body(preview)
    assert_only_person_can_send(support, person, url, body, key=key)
    assert rollbacks.pointer(skill) == first.number
    assert result(support.get(f"{url}receipts/{key}/"))["path"] == "label_move"


def test_support_session_cannot_send_a_protected_rollback_for_review(
    support, person, protected, reviewer
):
    skill, _, second, event = protected
    url = rollbacks.url(skill)
    preview = result(support.get(url, {"event_id": str(event.pk)}))
    assert preview["path"] == "release_request"
    body = rollbacks.body(
        preview,
        packet=preview["release"]["packet"],
        expected_fingerprint=preview["release"]["fingerprint"],
        recipient_ids=[str(reviewer.pk)],
    )
    sent = assert_only_person_can_send(support, person, url, body, status=201)
    assert result(sent, 201)["request"]["status"] == "pending"
    assert rollbacks.pointer(skill) == second.number
