"""Version evaluations: an external agent version on an immutable dataset version.

FA runs the pinned agent version over every case of the pinned dataset version
and returns exactly one server-computed verdict per case. The agent endpoint is
faked at the one place FA dials (tfc.utils.outbound_destination.request); the
evaluators are faked at model_hub.services.version_evaluations.run_evaluator_version.
"""

import json
import logging
import socket
import uuid
from datetime import timedelta
from importlib import import_module
from pathlib import Path

import pytest
import requests
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.key_scopes import SCOPE_EVALUATIONS_RUN
from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.tests.personal_keys import personal_key_for, session_client_for
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import ExperimentRunItem
from model_hub.models.version_evaluations import VersionEvaluation
from model_hub.services import version_evaluation_digest as digest
from model_hub.services import version_evaluations as service
from model_hub.tests.eval_version_rewrite import allow_content_rewrites
from tfc.constants.roles import OrganizationRoles
from tfc.utils import outbound_destination

BASE = "/model-hub/version-evaluations/"
ORIGIN_URL = BASE + "endpoint-origin/"
ORIGIN = "https://agent.example.com"
AGENT_URL = ORIGIN + "/a2a"
TOKEN = "run-token-" + "k9x2m7q4z8w1v5b3"
PUBLIC_IP = "93.184.216.34"
CONTENT_HASH = "c" * 64


# ------------------------------------------------------------------ fixtures


class Agent:
    """Records each dial and answers per the question text."""

    def __init__(self):
        self.calls = []
        self.status = {}
        self.redirect = False

    def __call__(self, *, method, url, headers, data, timeout):
        body = json.loads(data)
        text = body["params"]["message"]["parts"][0]["text"]
        self.calls.append({"url": url, "headers": dict(headers), "text": text})
        response = requests.Response()
        response.status_code = 302 if self.redirect else self.status.get(text, 200)
        if self.redirect:
            response.headers["Location"] = "https://elsewhere.example.net/steal"
        response._content = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "kind": "message",
                    "role": "agent",
                    "parts": [{"kind": "text", "text": f"answer to {text}"}],
                },
            }
        ).encode()
        return response


@pytest.fixture
def agent(monkeypatch):
    fake = Agent()
    monkeypatch.setattr(outbound_destination, "request", fake)
    return fake


@pytest.fixture
def dns(monkeypatch):
    """Hostnames resolve to ``table`` (public by default); localhost stays real."""
    table = {"agent.example.com": PUBLIC_IP}
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host in table:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return table


@pytest.fixture
def scores(monkeypatch):
    """Evaluator results per (question text, template version number)."""

    class Scores(dict):
        calls = 0
        hook = None

    table = Scores()

    def fake(template, version, inputs, organization_id, workspace_id):
        table.calls += 1
        if table.hook:
            table.hook(inputs)
        return table.get((inputs["input"], version.version_number), ("assessed", 1))

    monkeypatch.setattr(service, "run_evaluator_version", fake)
    return table


def _template(organization, workspace, name, **fields):
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "required_keys": ["input"]},
    )
    version = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot={"output": "Pass/Fail"},
        criteria="Is the answer right?",
        model="turing_large",
        output_type_normalized="pass_fail",
        **fields,
    )
    return template, version


class World:
    pass


@pytest.fixture
def world(db, user, organization, workspace, dns, agent, scores):
    w = World()
    w.user, w.organization, w.workspace = user, organization, workspace
    w.dataset = Dataset.objects.create(
        name="Cases",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    w.version = DatasetVersion.objects.create(
        dataset=w.dataset,
        organization=organization,
        workspace=workspace,
        content_hash=CONTENT_HASH,
    )
    w.items = [
        DatasetVersionItem.objects.create(
            dataset_version=w.version, input={"text": f"q{n}"}, expected={"text": "a"}
        )
        for n in range(4)
    ]
    w.case_ids = sorted(str(item.example_id) for item in w.items)
    w.template_a, w.version_a = _template(organization, workspace, "right")
    w.template_b, w.version_b = _template(organization, workspace, "polite")
    w.key, w.secret = _key(user, organization, workspace, scope=SCOPE_EVALUATIONS_RUN)
    w.client = _client(w.key, w.secret)
    w.register_origin = lambda: w.client.put(
        ORIGIN_URL, {"origin": ORIGIN}, format="json"
    )
    assert w.register_origin().status_code == 200
    return w


def _key(user, organization, workspace, **fields):
    secret = f"secret_{uuid.uuid4().hex}"
    key = personal_key_for(
        user,
        organization,
        workspace=workspace,
        name=f"key {uuid.uuid4().hex[:8]}",
        api_key=f"ve_{uuid.uuid4().hex}",
        secret_key=secret,
        **fields,
    )
    return key, secret


def _client(key, secret):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


def body(w, evaluation_id=None, **over):
    expires = timezone.now() + timedelta(hours=1)
    data = {
        "evaluationId": evaluation_id or f"eval-{uuid.uuid4().hex[:10]}",
        "target": {
            "agentId": "agent-1",
            "version": "7",
            "definitionDigest": "sha256:ab",
        },
        "dataset": {
            "source": "dsx",
            "datasetId": str(w.dataset.id),
            "datasetVersion": str(w.version.id),
        },
        "evaluators": [
            {"templateId": str(w.template_a.id), "version": 1},
            {"templateId": str(w.template_b.id), "version": 1},
        ],
        "endpoint": {"protocol": "a2a", "url": AGENT_URL},
        "runCredential": {"token": TOKEN, "expiresAt": expires.isoformat()},
    }
    data.update(over)
    return data


def create(w, **over):
    response = w.client.post(BASE, body(w, **over), format="json")
    assert response.status_code == 202, response.content
    return response.json()["evaluationId"]


def run(evaluation_id, **kwargs):
    return service.execute(
        VersionEvaluation.objects.get(evaluation_id=evaluation_id).id, **kwargs
    )


def read(w, evaluation_id):
    response = w.client.get(f"{BASE}{evaluation_id}/")
    assert response.status_code == 200, response.content
    return response.json()


def verdicts(w, evaluation_id):
    response = w.client.get(f"{BASE}{evaluation_id}/verdicts/")
    assert response.status_code == 200, response.content
    return response.json()


# ----------------------------------------------------- verdicts and the echo


def test_one_verdict_per_case_for_pass_fail_failed_item_and_unassessed(
    world, agent, scores
):
    texts = {i.input["text"]: str(i.example_id) for i in world.items}
    scores[("q1", 1)] = ("assessed", 0)  # evaluator a fails q1
    scores[("q3", 1)] = ("not_assessed", None)  # evaluator a cannot assess q3
    scores[("q3", 1)] = ("not_assessed", None)
    agent.status["q2"] = 500  # the agent fails q2
    evaluation_id = create(world)
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["status"] == "completed"
    page = verdicts(world, evaluation_id)
    assert page["next"] is None
    by_case = {v["caseId"]: v for v in page["verdicts"]}
    assert len(page["verdicts"]) == len(world.items) == len(by_case)
    assert [v["caseId"] for v in page["verdicts"]] == world.case_ids
    assert by_case[texts["q0"]]["verdict"] == "pass"
    assert by_case[texts["q1"]]["verdict"] == "fail"
    assert by_case[texts["q2"]]["verdict"] == "error"
    assert by_case[texts["q3"]]["verdict"] == "error"
    assert done["counts"] == {"cases": 4, "pass": 1, "fail": 1, "error": 2}
    assert done["dataset"]["caseIds"] == world.case_ids


def test_score_only_when_exactly_one_evaluator_yields_a_number(world, scores):
    scores[("q0", 1)] = ("assessed", 1)
    scores[("q0", 2)] = ("assessed", 1)
    evaluation_id = create(
        world, evaluators=[{"templateId": str(world.template_a.id), "version": 1}]
    )
    run(evaluation_id)
    assert all("score" in v for v in verdicts(world, evaluation_id)["verdicts"])
    second = create(world)
    run(second)
    assert all("score" not in v for v in verdicts(world, second)["verdicts"])


def test_the_request_echo_is_exact(world):
    data = body(world)
    response = world.client.post(BASE, data, format="json")
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    got = read(world, data["evaluationId"])
    assert got["target"] == data["target"]
    assert got["dataset"] == data["dataset"]
    assert got["evaluators"] == data["evaluators"]
    assert got["evaluatorDigest"] == response.json()["evaluatorDigest"]
    assert "caseIds" not in got["dataset"]
    run(data["evaluationId"])
    after = read(world, data["evaluationId"])
    assert {k: after["dataset"][k] for k in data["dataset"]} == data["dataset"]
    assert after["target"] == data["target"]


def test_verdicts_before_terminal_are_a_conflict(world):
    evaluation_id = create(world)
    response = world.client.get(f"{BASE}{evaluation_id}/verdicts/")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_terminal"


def test_the_agent_is_called_once_per_case_with_the_bearer_credential(world, agent):
    evaluation_id = create(world)
    run(evaluation_id)
    assert len(agent.calls) == 4
    assert {c["url"] for c in agent.calls} == {AGENT_URL}
    assert {c["headers"]["Authorization"] for c in agent.calls} == {f"Bearer {TOKEN}"}
    assert sorted(c["text"] for c in agent.calls) == ["q0", "q1", "q2", "q3"]


# ------------------------------------------------------ idempotency, tenancy


def test_same_body_is_the_same_evaluation_and_a_different_body_conflicts(world):
    data = body(world, "idem-1")
    first = world.client.post(BASE, data, format="json")
    again = world.client.post(BASE, data, format="json")
    assert first.status_code == again.status_code == 202
    assert first.json() == again.json()
    assert VersionEvaluation.objects.filter(evaluation_id="idem-1").count() == 1
    other = dict(data, target={**data["target"], "version": "8"})
    response = world.client.post(BASE, other, format="json")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


def test_a_missing_or_foreign_dataset_or_version_is_the_same_not_found(world, db, dns):
    foreign_org = Organization.objects.create(name="Other org")
    foreign_ds = Dataset.objects.create(
        name="Theirs",
        organization=foreign_org,
        user=world.user,
        column_order=[],
        column_config={},
    )
    foreign_version = DatasetVersion.objects.create(
        dataset=foreign_ds, content_hash="d" * 64
    )
    other_ds = Dataset.objects.create(
        name="Mine too",
        organization=world.organization,
        workspace=world.workspace,
        user=world.user,
        column_order=[],
        column_config={},
    )
    other_version = DatasetVersion.objects.create(
        dataset=other_ds, content_hash="e" * 64
    )
    attempts = [
        {"datasetId": str(foreign_ds.id), "datasetVersion": str(foreign_version.id)},
        {"datasetId": str(uuid.uuid4()), "datasetVersion": str(world.version.id)},
        {"datasetId": str(world.dataset.id), "datasetVersion": str(uuid.uuid4())},
        # a version of a different dataset
        {"datasetId": str(world.dataset.id), "datasetVersion": str(other_version.id)},
    ]
    seen = set()
    for attempt in attempts:
        response = world.client.post(
            BASE,
            body(world, dataset={"source": "dsx", **attempt}),
            format="json",
        )
        assert response.status_code == 404, response.content
        seen.add(response.content)
    assert len(seen) == 1


@pytest.mark.parametrize("which", ["missing", "empty", "unknown", "foreign", "deleted"])
def test_evaluators_must_be_present_and_pinnable(world, which):
    data = body(world)
    if which == "missing":
        del data["evaluators"]
    elif which == "empty":
        data["evaluators"] = []
    elif which == "unknown":
        data["evaluators"] = [{"templateId": str(uuid.uuid4()), "version": 1}]
    elif which == "foreign":
        other = Organization.objects.create(name="Elsewhere")
        template, _ = _template(other, None, "theirs")
        data["evaluators"] = [{"templateId": str(template.id), "version": 1}]
    else:
        EvalTemplateVersion.all_objects.filter(id=world.version_a.id).update(
            deleted=True
        )
    response = world.client.post(BASE, data, format="json")
    assert response.status_code == 400


# ------------------------------------------------------------------ digests


def test_the_evaluator_digest_is_stable_under_reordering(world):
    a = {"templateId": str(world.template_a.id), "version": 1}
    b = {"templateId": str(world.template_b.id), "version": 1}
    first = world.client.post(BASE, body(world, "d1", evaluators=[a, b]), format="json")
    second = world.client.post(
        BASE, body(world, "d2", evaluators=[b, a]), format="json"
    )
    assert first.json()["evaluatorDigest"] == second.json()["evaluatorDigest"]
    only_a = world.client.post(BASE, body(world, "d3", evaluators=[a]), format="json")
    assert only_a.json()["evaluatorDigest"] != first.json()["evaluatorDigest"]


@pytest.mark.parametrize(
    "change",
    [
        {"criteria": "A different question"},
        {"model": "other-model"},
        {"prompt_messages": [{"role": "system", "content": "new"}]},
        {"config_snapshot": {"output": "score"}},
        {"pass_threshold": 0.9},
    ],
)
def test_the_evaluator_digest_changes_when_a_pinned_versions_content_changes(
    world, change
):
    first = world.client.post(BASE, body(world, "c1"), format="json")
    with allow_content_rewrites():
        EvalTemplateVersion.all_objects.filter(id=world.version_a.id).update(**change)
    second = world.client.post(BASE, body(world, "c2"), format="json")
    assert first.json()["evaluatorDigest"] != second.json()["evaluatorDigest"]


def test_display_only_changes_leave_the_digest_alone(world):
    first = world.client.post(BASE, body(world, "x1"), format="json")
    with allow_content_rewrites():
        EvalTemplateVersion.all_objects.filter(id=world.version_a.id).update(
            is_default=False, eval_tags=["a", "b"]
        )
    second = world.client.post(BASE, body(world, "x2"), format="json")
    assert first.json()["evaluatorDigest"] == second.json()["evaluatorDigest"]


def test_every_eval_template_version_field_is_hashed_or_excluded():
    fields = {f.name for f in EvalTemplateVersion._meta.concrete_fields}
    assert digest.HASHED_FIELDS | digest.EXCLUDED_FIELDS == fields, (
        "A new EvalTemplateVersion field must be classified as hashed or excluded "
        "in version_evaluation_digest.py"
    )
    assert not digest.HASHED_FIELDS & digest.EXCLUDED_FIELDS
    assert set(digest.hashed_field_names()) == digest.HASHED_FIELDS


def test_a_pinned_version_that_changes_before_the_run_fails_it_as_evaluator_changed(
    world, agent
):
    evaluation_id = create(world)
    with allow_content_rewrites():
        EvalTemplateVersion.all_objects.filter(id=world.version_b.id).update(
            criteria="changed"
        )
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["status"] == "failed"
    assert done["failureCode"] == "evaluator_changed"
    assert agent.calls == []
    assert {v["verdict"] for v in verdicts(world, evaluation_id)["verdicts"]} == {
        "error"
    }


def test_a_pinned_version_that_changes_during_the_run_stops_it_as_evaluator_changed(
    world, agent, scores
):
    def change_once(inputs):
        with allow_content_rewrites():
            EvalTemplateVersion.all_objects.filter(id=world.version_a.id).update(
                criteria="drifted"
            )

    scores.hook = change_once
    evaluation_id = create(world)
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["status"] == "failed"
    assert done["failureCode"] == "evaluator_changed"
    assert len(agent.calls) < 4
    assert len(verdicts(world, evaluation_id)["verdicts"]) == 4


def test_a_dataset_version_whose_content_hash_changed_fails_at_read(world):
    evaluation_id = create(world)
    DatasetVersion.objects.filter(id=world.version.id).update(content_hash="f" * 64)
    done = read(world, evaluation_id)
    assert done["status"] == "failed"
    assert done["failureCode"] == "dataset_version_changed"


def test_a_dataset_version_whose_content_hash_changed_fails_at_start(world, agent):
    evaluation_id = create(world)
    DatasetVersion.objects.filter(id=world.version.id).update(content_hash="f" * 64)
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["failureCode"] == "dataset_version_changed"
    assert agent.calls == []


# --------------------------------------------------------------- credential


@pytest.mark.parametrize("seconds", [60, 299, 7201, 86400])
def test_credential_expiry_outside_five_minutes_to_two_hours_is_refused(world, seconds):
    expires = timezone.now() + timedelta(seconds=seconds)
    response = world.client.post(
        BASE,
        body(world, runCredential={"token": TOKEN, "expiresAt": expires.isoformat()}),
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "credential_expiry"


def test_credential_expiry_inside_the_bounds_is_accepted(world):
    for seconds in (330, 7100):
        expires = timezone.now() + timedelta(seconds=seconds)
        response = world.client.post(
            BASE,
            body(
                world, runCredential={"token": TOKEN, "expiresAt": expires.isoformat()}
            ),
            format="json",
        )
        assert response.status_code == 202


def test_expiry_mid_run_finishes_the_rest_as_error_and_completes(world, agent):
    evaluation_id = create(world)
    ticks = iter([False, True, True, True, True, True])
    start = timezone.now()
    clock = lambda: start + timedelta(hours=3) if next(ticks) else start  # noqa: E731
    run(evaluation_id, now=clock)
    done = read(world, evaluation_id)
    assert done["status"] == "completed"
    assert done["failureCode"] == "credential_expired"
    assert len(agent.calls) == 1
    kinds = [v["verdict"] for v in verdicts(world, evaluation_id)["verdicts"]]
    assert len(kinds) == 4 and kinds.count("error") == 3
    assert (
        VersionEvaluation.objects.get(evaluation_id=evaluation_id).encrypted_credential
        is None
    )


def test_an_expired_credential_is_applied_at_read_when_no_worker_ran(world, agent):
    evaluation_id = create(world)
    VersionEvaluation.objects.filter(evaluation_id=evaluation_id).update(
        credential_expires_at=timezone.now() - timedelta(seconds=1)
    )
    done = read(world, evaluation_id)
    assert done["status"] == "completed"
    assert done["failureCode"] == "credential_expired"
    assert agent.calls == []


def test_the_ciphertext_is_stored_then_gone_at_terminal(world):
    evaluation_id = create(world)
    row = VersionEvaluation.objects.get(evaluation_id=evaluation_id)
    assert row.encrypted_credential
    assert TOKEN.encode() not in bytes(row.encrypted_credential)
    run(evaluation_id)
    row.refresh_from_db()
    assert row.encrypted_credential is None


def test_the_ciphertext_is_gone_at_cancel(world):
    evaluation_id = create(world)
    response = world.client.post(f"{BASE}{evaluation_id}/cancel/", {}, format="json")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    row = VersionEvaluation.objects.get(evaluation_id=evaluation_id)
    assert row.encrypted_credential is None
    kinds = {v["verdict"] for v in verdicts(world, evaluation_id)["verdicts"]}
    assert kinds == {"error"}


def test_cancel_mid_run_stops_calling_the_agent_and_finishes_the_rest_as_error(
    world, agent, scores
):
    evaluation_id = create(world)
    scores.hook = lambda inputs: world.client.post(
        f"{BASE}{evaluation_id}/cancel/", {}, format="json"
    )
    run(evaluation_id)
    assert read(world, evaluation_id)["status"] == "cancelled"
    assert len(agent.calls) == 1
    page = verdicts(world, evaluation_id)["verdicts"]
    assert len(page) == 4
    assert sum(v["verdict"] == "error" for v in page) >= 3


def test_the_token_appears_in_no_response_and_no_log_line(world, agent, caplog):
    caplog.set_level(logging.NOTSET)
    bodies = []

    def remember(response):
        bodies.append(response.content)
        return response

    data = body(world, "grep-1")
    remember(world.client.post(BASE, data, format="json"))
    remember(world.client.post(BASE, data, format="json"))
    remember(world.client.get(f"{BASE}grep-1/"))
    run("grep-1")
    remember(world.client.get(f"{BASE}grep-1/"))
    remember(world.client.get(f"{BASE}grep-1/verdicts/"))
    remember(world.client.get(ORIGIN_URL))
    remember(world.client.put(ORIGIN_URL, {"origin": ORIGIN}, format="json"))
    remember(world.client.post(f"{BASE}grep-1/cancel/", {}, format="json"))
    second = body(world, "grep-2")
    remember(world.client.post(BASE, second, format="json"))
    remember(world.client.post(f"{BASE}grep-2/cancel/", {}, format="json"))
    remember(
        world.client.post(
            BASE, dict(second, evaluationId="grep-3", evaluators=[]), format="json"
        )
    )
    remember(
        world.client.post(
            BASE, dict(second, evaluationId="grep-1", target={}), format="json"
        )
    )
    assert bodies and all(TOKEN.encode() not in blob for blob in bodies)
    logged = "\n".join(
        record.getMessage() + " " + str(getattr(record, "__dict__", {}))
        for record in caplog.records
    )
    assert caplog.records
    assert TOKEN not in logged
    stored = json.dumps(
        list(ExperimentRunItem.objects.values("output", "error", "metadata")),
        default=str,
    )
    assert TOKEN not in stored


# ----------------------------------------------------------------- endpoint


def test_with_no_origin_registered_every_create_is_refused(world):
    from model_hub.models.version_evaluations import AgentEndpointOrigin

    AgentEndpointOrigin.objects.all().delete()
    response = world.client.post(BASE, body(world), format="json")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "endpoint_origin"


@pytest.mark.parametrize(
    "url",
    [
        "https://other.example.com/a2a",
        "https://agent.example.com.evil.net/a2a",
        "http://agent.example.com/a2a",
        "https://agent.example.com:8443/a2a",
        "https://user:pw@agent.example.com/a2a",
    ],
)
def test_a_url_outside_the_registered_origin_is_refused(world, dns, url):
    dns["other.example.com"] = PUBLIC_IP
    dns["agent.example.com.evil.net"] = PUBLIC_IP
    response = world.client.post(
        BASE, body(world, endpoint={"protocol": "a2a", "url": url}), format="json"
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "endpoint_origin"


def test_a_member_cannot_register_the_origin(world, organization, workspace):
    from accounts.models.user import User

    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:6]}@futureagi.com",
        password="pw-pw-pw-123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    key, secret = _key(member, organization, workspace, scope=SCOPE_EVALUATIONS_RUN)
    client = _client(key, secret)
    assert (
        client.put(
            ORIGIN_URL, {"origin": "https://other.example.com"}, format="json"
        ).status_code
        == 403
    )
    assert client.get(ORIGIN_URL).status_code == 403
    assert world.client.get(ORIGIN_URL).json() == {"origin": ORIGIN}


@pytest.mark.parametrize(
    "origin",
    [
        "https://10.0.0.5",
        "https://192.168.1.1",
        "https://127.0.0.1",
        "https://localhost",
        "https://169.254.169.254",
        "https://[::1]",
        "https://[fe80::1]",
        "https://0.0.0.0",
        "http://agent.example.com",
        "https://agent.example.com/path",
    ],
)
def test_private_loopback_and_link_local_origins_are_refused_at_registration(
    world, origin
):
    response = world.client.put(ORIGIN_URL, {"origin": origin}, format="json")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "endpoint_origin"
    assert world.client.get(ORIGIN_URL).json() == {"origin": ORIGIN}


@pytest.mark.parametrize(
    "address", ["10.1.2.3", "127.0.0.1", "169.254.169.254", "::1", "fe80::1"]
)
def test_a_hostname_that_resolves_to_a_private_address_is_refused_at_registration(
    world, dns, address
):
    dns["rebind.example.com"] = address
    response = world.client.put(
        ORIGIN_URL, {"origin": "https://rebind.example.com"}, format="json"
    )
    assert response.status_code == 400


def test_dns_is_checked_again_at_dial_time(world, dns, agent):
    evaluation_id = create(world)
    dns["agent.example.com"] = (
        "169.254.169.254"  # the name now resolves to a private address
    )
    run(evaluation_id)
    assert agent.calls == []
    page = verdicts(world, evaluation_id)["verdicts"]
    assert {v["verdict"] for v in page} == {"error"}


def test_a_redirect_is_not_followed_and_the_case_ends_as_error(world, agent):
    agent.redirect = True
    evaluation_id = create(world)
    run(evaluation_id)
    assert {c["url"] for c in agent.calls} == {AGENT_URL}
    assert all("elsewhere.example.net" not in c["url"] for c in agent.calls)
    page = verdicts(world, evaluation_id)["verdicts"]
    assert {v["verdict"] for v in page} == {"error"}


# -------------------------------------------------------------------- scope


def test_an_observe_read_key_is_refused_on_every_route(
    world, user, organization, workspace
):
    key, secret = _key(user, organization, workspace, scope="observe:read")
    client = _client(key, secret)
    assert client.post(BASE, body(world), format="json").status_code == 403
    assert client.get(f"{BASE}whatever/").status_code == 403
    assert client.put(ORIGIN_URL, {"origin": ORIGIN}, format="json").status_code == 403


def test_a_default_full_key_is_refused_on_every_route(
    world, user, organization, workspace
):
    key, secret = _key(user, organization, workspace)  # as created today: scope full
    assert key.scope == "full"
    client = _client(key, secret)
    refused = client.post(BASE, body(world), format="json")
    assert refused.status_code == 403
    assert "scope" in refused.content.decode()
    assert client.post(BASE, body(world), format="json").status_code == 403
    assert client.get(f"{BASE}whatever/").status_code == 403
    assert client.get(f"{BASE}whatever/verdicts/").status_code == 403
    assert client.post(f"{BASE}whatever/cancel/", {}, format="json").status_code == 403
    assert client.put(ORIGIN_URL, {"origin": ORIGIN}, format="json").status_code == 403
    assert client.get(ORIGIN_URL).status_code == 403


def test_a_session_caller_is_refused(world, user, organization, workspace):
    client = session_client_for(user, organization, workspace)
    assert client.post(BASE, body(world), format="json").status_code == 403


def test_only_a_key_explicitly_holding_the_scope_passes(world):
    assert world.client.post(BASE, body(world), format="json").status_code == 202


def test_the_scope_key_is_refused_on_every_other_route(world):
    other = world.client.get("/accounts/key/get_secret_keys/")
    assert other.status_code == 403
    assert (
        world.client.post("/model-hub/experiment-runs/", {}, format="json").status_code
        == 403
    )


def test_the_scope_is_never_a_default_and_no_migration_grants_it(
    db, user, organization
):
    field = OrgApiKey._meta.get_field("scope")
    assert field.default == "full"
    assert field.db_default == "full"
    key = OrgApiKey.no_workspace_objects.create(
        user=user, organization=organization, type="user"
    )
    key.refresh_from_db()
    assert key.scope == "full"
    root = Path(import_module("accounts").__file__).parent / "migrations"
    for path in root.glob("*.py"):
        text = path.read_text()
        if SCOPE_EVALUATIONS_RUN in text:
            assert (
                "RunPython" not in text
                and "RunSQL" not in text
                and ".update(" not in text
            )
    models_root = Path(import_module("model_hub").__file__).parent / "migrations"
    for path in models_root.glob("*.py"):
        assert (
            SCOPE_EVALUATIONS_RUN not in path.read_text()
            or "orgapikey" not in path.read_text().lower()
        )


def test_an_unexpected_failure_still_ends_terminal_with_the_credential_gone(
    world, scores
):
    def boom(inputs):
        raise RuntimeError("scorer exploded")

    scores.hook = boom
    evaluation_id = create(world)
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["status"] == "failed"
    row = VersionEvaluation.objects.get(evaluation_id=evaluation_id)
    assert row.encrypted_credential is None
    assert len(verdicts(world, evaluation_id)["verdicts"]) == 4
    from model_hub.models.experiments import ExperimentRun

    assert ExperimentRun.objects.get(id=row.run_id).status in ("failed", "cancelled")


def test_reading_the_origin_before_registration_answers_null(world):
    from model_hub.models.version_evaluations import AgentEndpointOrigin

    AgentEndpointOrigin.objects.all().delete()
    assert world.client.get(ORIGIN_URL).json() == {"origin": None}


# ------------------------------------------- digest covers the live template


def test_every_eval_template_field_is_hashed_or_excluded():
    fields = {f.name for f in EvalTemplate._meta.concrete_fields}
    assert digest.TEMPLATE_HASHED_FIELDS | digest.TEMPLATE_EXCLUDED_FIELDS == fields, (
        "A new EvalTemplate field must be classified as hashed or excluded "
        "in version_evaluation_digest.py"
    )
    assert not digest.TEMPLATE_HASHED_FIELDS & digest.TEMPLATE_EXCLUDED_FIELDS
    assert set(digest.template_hashed_field_names()) == digest.TEMPLATE_HASHED_FIELDS


def _edit_template(template, **fields):
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(**fields)


@pytest.mark.parametrize(
    "change",
    [
        {"config": {"eval_type_id": "CustomCodeEval", "code": "return 1"}},
        {"config": {"eval_type_id": "AgentEvaluator", "required_keys": ["input"]}},
        {"eval_type": "code"},
        {"choices": ["yes", "no"]},
        {"choice_scores": {"yes": 1.0, "no": 0.0}},
        {"criteria": "Another question"},
        {"model": "another-model"},
    ],
)
def test_a_live_template_edit_after_pinning_fails_the_run_as_evaluator_changed(
    world, agent, change
):
    evaluation_id = create(world)
    _edit_template(world.template_b, **change)
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["status"] == "failed"
    assert done["failureCode"] == "evaluator_changed"
    assert agent.calls == []


def test_a_template_code_edit_after_pinning_is_caught_on_a_custom_code_template(
    world, agent
):
    code_config = {"eval_type_id": "CustomCodeEval", "code": "return 1"}
    _edit_template(world.template_a, config=code_config, eval_type="code")
    evaluation_id = create(world)
    _edit_template(
        world.template_a, config={**code_config, "code": "return 0"}, eval_type="code"
    )
    run(evaluation_id)
    done = read(world, evaluation_id)
    assert done["status"] == "failed"
    assert done["failureCode"] == "evaluator_changed"
    assert agent.calls == []


def test_the_evaluator_digest_changes_when_the_live_template_changes(world):
    first = world.client.post(BASE, body(world, "t1"), format="json")
    _edit_template(
        world.template_a,
        config={"eval_type_id": "CustomCodeEval", "code": "return 1"},
    )
    second = world.client.post(BASE, body(world, "t2"), format="json")
    assert first.json()["evaluatorDigest"] != second.json()["evaluatorDigest"]


def test_display_only_template_edits_do_not_fail_the_run(world, agent):
    evaluation_id = create(world)
    _edit_template(
        world.template_b,
        description="Reworded",
        eval_tags=["x"],
        visible_ui=False,
    )
    run(evaluation_id)
    assert read(world, evaluation_id)["status"] == "completed"
    assert len(agent.calls) == 4


# ------------------------------------------------------- credential sweeper


def _age(evaluation_id, **fields):
    VersionEvaluation.objects.filter(evaluation_id=evaluation_id).update(**fields)


def _row(evaluation_id):
    return VersionEvaluation.objects.get(evaluation_id=evaluation_id)


def test_the_sweeper_deletes_the_credential_of_a_queued_evaluation_past_expiry(
    world, agent
):
    evaluation_id = create(world)
    _age(evaluation_id, credential_expires_at=timezone.now() - timedelta(minutes=1))
    assert _row(evaluation_id).encrypted_credential is not None
    service.sweep_stale()
    row = _row(evaluation_id)
    assert row.encrypted_credential is None
    assert row.status == "completed"
    assert row.failure_code == "credential_expired"
    assert agent.calls == []


def test_the_sweeper_ends_a_run_killed_midway_and_finishes_its_cases_as_error(
    world, agent, scores
):
    evaluation_id = create(world)

    def killed(inputs):
        if scores.calls == 2:
            raise SystemExit  # a time-limit kill: nothing downstream runs

    scores.hook = killed
    with pytest.raises(SystemExit):
        run(evaluation_id)
    scores.hook = None
    row = _row(evaluation_id)
    assert row.status == "running"
    assert row.encrypted_credential is not None
    _age(
        evaluation_id,
        created_at=timezone.now() - timedelta(seconds=service.STUCK_SECONDS + 60),
    )
    service.sweep_stale()
    row = _row(evaluation_id)
    assert row.status == "failed"
    assert row.failure_code == "execution_failed"
    assert row.encrypted_credential is None
    page = verdicts(world, evaluation_id)
    assert len(page["verdicts"]) == len(world.items)
    assert {v["verdict"] for v in page["verdicts"]} <= {"pass", "fail", "error"}
    assert sum(v["verdict"] == "error" for v in page["verdicts"]) >= 1
    states = set(
        ExperimentRunItem.no_workspace_objects.filter(run=row.run).values_list(
            "status", flat=True
        )
    )
    assert states <= {"completed", "failed", "skipped"}


def test_the_sweeper_leaves_live_evaluations_alone(world):
    evaluation_id = create(world)
    other = create(world)
    _age(other, status="running")
    service.sweep_stale()
    for key in (evaluation_id, other):
        assert _row(key).encrypted_credential is not None
    assert _row(evaluation_id).status == "queued"
    assert _row(other).status == "running"


def test_the_sweeper_is_a_scheduled_task():
    from tfc.celery import celery_app

    entry = celery_app.conf.beat_schedule["sweep_version_evaluations"]
    assert entry["task"] == "model_hub.sweep_version_evaluations"
    from model_hub.tasks import version_evaluations as tasks

    assert tasks.sweep_version_evaluations.name == entry["task"]


# ---------------------------------------------------------- organization filter


def test_the_template_lookup_is_scoped_to_the_callers_organization(world):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        create(world)
    lookups = [
        q["sql"]
        for q in queries.captured_queries
        if 'FROM "model_hub_evaltemplate" WHERE' in q["sql"]
    ]
    assert lookups, "the evaluator template lookup was not captured"
    assert all('"organization_id"' in sql.split(" WHERE ", 1)[1] for sql in lookups)


def test_a_foreign_template_id_reads_the_same_as_an_unknown_one(world):
    other = Organization.objects.create(name="Elsewhere")
    theirs, _ = _template(other, None, "theirs")
    foreign = world.client.post(
        BASE,
        body(
            world,
            "f1",
            evaluators=[{"templateId": str(theirs.id), "version": 1}],
        ),
        format="json",
    )
    unknown = world.client.post(
        BASE,
        body(
            world,
            "f2",
            evaluators=[{"templateId": str(uuid.uuid4()), "version": 1}],
        ),
        format="json",
    )
    assert foreign.status_code == unknown.status_code == 400
    assert foreign.json() == unknown.json()
