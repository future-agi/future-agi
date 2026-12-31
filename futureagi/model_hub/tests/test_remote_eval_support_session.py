"""Support sessions cannot create, edit, probe, or enqueue remote scorers."""

import inspect
import uuid
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from rest_framework import status
from rest_framework.views import APIView

from accounts.authentication import decrypt_message
from accounts.models.auth_token import SOS_ORIGIN, AuthToken
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.permissions import RefusesSupportWritesMixin
from integrations.services.credentials import CredentialManager
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.models.remote_eval import RemoteEvalConfig, RemoteEvalJob
from model_hub.services import remote_eval as remote_eval_service
from model_hub.tasks import remote_eval as remote_eval_tasks
from model_hub.views import remote_eval
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in
from tfc.utils.ssrf_post import PostResult

pytestmark = [pytest.mark.django_db, pytest.mark.api]

CREATE_URL = "/model-hub/eval-templates/create-remote/"
TEST_URL = "/model-hub/eval-templates/remote/test/"
SAVED_TOKEN = "fixture-saved-remote-token"
NEW_TOKEN = "fixture-new-remote-token"


@pytest.fixture(autouse=True)
def _encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


def _detail_url(template_id, suffix=""):
    return f"/model-hub/eval-templates/{template_id}/remote/{suffix}"


def _job_url(job_id):
    return f"/model-hub/eval-templates/remote/jobs/{job_id}/"


def _definition(**changes):
    return {
        "url": "https://scorer.example.com/score",
        "auth": {"kind": "bearer", "token": SAVED_TOKEN},
        "mapping": {"question": "prompt"},
        "output": {"type": "score"},
        "timeout_ms": 5000,
        "retries": 0,
        "calls_at_a_time": 1,
        "send": "row",
        **changes,
    }


@pytest.fixture
def support(user, workspace):
    """A real support session minted for the user."""
    access = start_sos_session(user, source="remote-eval")["access"]
    token = AuthToken.no_workspace_objects.get(id=decrypt_message(access)["id"])
    assert token.auth_origin == SOS_ORIGIN
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture(params=["owner", "member"])
def insider(request, user, organization, workspace):
    """The owner, or a workspace member, on their own sign-in."""
    person = user
    if request.param == "member":
        person = _make_workspace_user(
            organization,
            workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="remote-eval-member",
        )
    client = sign_in(person, workspace=workspace)
    tokens = AuthToken.no_workspace_objects.filter(user=person)
    assert not tokens.filter(auth_origin=SOS_ORIGIN).exists()
    return client


@pytest.fixture
def remote_env(organization, workspace, user, monkeypatch):
    """A saved remote scorer, settled experiment run, and recorded remote job."""
    monkeypatch.setattr(
        remote_eval_service, "resolve_all", lambda host, *args: ["93.184.216.34"]
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Remote eval dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version, status="completed"
    )
    example_ids = []
    for text in ("first", "second"):
        example_id = uuid.uuid4()
        example_ids.append(str(example_id))
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example_id,
            status="completed",
            input={"prompt": text},
            output="answer",
        )
    owner_client = sign_in(user, workspace=workspace)
    created = owner_client.post(
        CREATE_URL,
        {
            "name": "saved_remote_scorer",
            "description": "original description",
            "remote": _definition(),
        },
        format="json",
    )
    assert created.status_code == status.HTTP_200_OK, created.content
    template_id = created.json()["result"]["id"]
    template = EvalTemplate.no_workspace_objects.get(id=template_id)
    job = RemoteEvalJob.objects.create(
        template=template,
        run=run,
        definition={
            "remote": template.config["remote"],
            "pass_threshold": template.pass_threshold,
            "version_id": template.config["remote_version_id"],
        },
        encrypted_credentials=CredentialManager.encrypt({"token": SAVED_TOKEN}),
        row_ids=example_ids,
        status="done",
        sent=len(example_ids),
        total=len(example_ids),
    )
    return {"template": template, "run": run, "job": job}


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "support_session"
    assert payload["detail"] == RefusesSupportSession.message


def test_only_mutating_remote_eval_views_refuse_support_sessions():
    """Mutating remote-eval views guard writes first; RemoteJobView stays open."""
    views = {
        view.__name__: view
        for view in vars(remote_eval).values()
        if inspect.isclass(view)
        and issubclass(view, APIView)
        and view.__module__ == remote_eval.__name__
    }
    guarded = {
        "RemoteCreateView",
        "RemoteDetailView",
        "RemoteScoreRunView",
        "RemoteTestView",
    }
    read_only = {"RemoteJobView"}
    assert set(views) == guarded | read_only
    for name in guarded:
        view = views[name]
        assert view.__bases__[0] is RefusesSupportWritesMixin, name
        for override in ("get_permissions", "initial", "handle_exception"):
            assert override not in view.__dict__, (name, override)
    for name in read_only:
        assert not issubclass(views[name], RefusesSupportWritesMixin), name


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "sos_remote_scorer", "remote": _definition()},
        {"unexpected_field": True},
    ],
    ids=["valid-definition", "invalid-unknown-field"],
)
def test_support_session_cannot_create_remote_scorer(
    support, remote_env, monkeypatch, payload
):
    prepare_spy = Mock()
    monkeypatch.setattr(remote_eval, "prepare_definition", prepare_spy)
    before_templates = EvalTemplate.no_workspace_objects.count()
    before_configs = RemoteEvalConfig.objects.count()

    response = support.post(CREATE_URL, payload, format="json")

    _assert_refused(response)
    prepare_spy.assert_not_called()
    assert EvalTemplate.no_workspace_objects.count() == before_templates
    assert RemoteEvalConfig.objects.count() == before_configs


@pytest.mark.parametrize(
    "payload",
    [
        {"description": "tampered"},
        {"rotate_secret": True},
        {"unexpected_field": True},
    ],
    ids=["description-update", "rotate-secret", "invalid-unknown-field"],
)
def test_support_session_cannot_patch_remote_scorer(
    support, remote_env, monkeypatch, payload
):
    prepare_spy = Mock()
    monkeypatch.setattr(remote_eval, "prepare_definition", prepare_spy)
    template = remote_env["template"]
    before_creds = bytes(
        RemoteEvalConfig.objects.get(template=template).encrypted_credentials
    )

    response = support.patch(_detail_url(template.id), payload, format="json")

    _assert_refused(response)
    prepare_spy.assert_not_called()
    saved = EvalTemplate.no_workspace_objects.get(id=template.id)
    assert saved.description == "original description"
    after_creds = bytes(
        RemoteEvalConfig.objects.get(template=template).encrypted_credentials
    )
    assert after_creds == before_creds


@pytest.mark.parametrize(
    "kind",
    ["saved-scorer", "unsaved-scorer", "invalid-unknown-field"],
)
def test_support_session_cannot_test_remote_scorer(
    support, remote_env, monkeypatch, kind
):
    call_spy = Mock()
    post_spy = Mock()
    monkeypatch.setattr(remote_eval, "call_scorer", call_spy)
    monkeypatch.setattr(remote_eval_service, "safe_post", post_spy)

    if kind == "saved-scorer":
        payload = {
            "template_id": str(remote_env["template"].id),
            "inputs": {"question": "hi"},
            "output": "yes",
        }
    elif kind == "unsaved-scorer":
        payload = {
            "remote": _definition(auth={"kind": "none"}),
            "inputs": {"question": "hi"},
            "output": "yes",
        }
    else:
        payload = {"unexpected_field": True}

    response = support.post(TEST_URL, payload, format="json")

    _assert_refused(response)
    call_spy.assert_not_called()
    post_spy.assert_not_called()


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid-unknown-field"])
def test_support_session_cannot_queue_remote_score_run(
    support, remote_env, monkeypatch, valid
):
    delay_spy = Mock()
    monkeypatch.setattr(remote_eval_tasks.score_remote_run, "delay", delay_spy)
    before_jobs = RemoteEvalJob.objects.count()
    payload = (
        {"run_id": str(remote_env["run"].id)} if valid else {"unexpected_field": True}
    )

    response = support.post(
        _detail_url(remote_env["template"].id, "score-run/"),
        payload,
        format="json",
    )

    _assert_refused(response)
    delay_spy.assert_not_called()
    assert RemoteEvalJob.objects.count() == before_jobs


def test_support_session_can_still_read_remote_scorer_and_job(support, remote_env):
    template = remote_env["template"]
    job = remote_env["job"]

    detail = support.get(_detail_url(template.id))
    assert detail.status_code == status.HTTP_200_OK, detail.content
    detail_result = detail.json()["result"]
    assert detail_result["id"] == str(template.id)
    assert detail_result["remote"]["auth"]["token_last4"] == SAVED_TOKEN[-4:]
    assert SAVED_TOKEN not in detail.content.decode()

    job_resp = support.get(_job_url(job.id))
    assert job_resp.status_code == status.HTTP_200_OK, job_resp.content
    job_result = job_resp.json()["result"]
    assert job_result["job_id"] == str(job.id)
    assert job_result["status"] == "done"


def test_insider_can_create_patch_test_and_score_remote_eval(
    insider, remote_env, monkeypatch
):
    post_spy = Mock(
        return_value=PostResult(status=200, body=b'{"score":0.8,"reason":"ok"}')
    )
    monkeypatch.setattr(remote_eval_service, "safe_post", post_spy)
    monkeypatch.setattr(remote_eval_tasks.score_remote_run, "delay", Mock())

    created = insider.post(
        CREATE_URL,
        {
            "name": "insider_remote_scorer",
            "remote": _definition(auth={"kind": "bearer", "token": NEW_TOKEN}),
        },
        format="json",
    )
    assert created.status_code == status.HTTP_200_OK, created.content
    new_id = created.json()["result"]["id"]

    patched = insider.patch(
        _detail_url(new_id),
        {"description": "updated by insider"},
        format="json",
    )
    assert patched.status_code == status.HTTP_200_OK, patched.content
    assert patched.json()["result"]["description"] == "updated by insider"

    tested = insider.post(
        TEST_URL,
        {"template_id": new_id, "inputs": {"question": "hi"}, "output": "yes"},
        format="json",
    )
    assert tested.status_code == status.HTTP_200_OK, tested.content
    post_spy.assert_called_once()

    queued = insider.post(
        _detail_url(new_id, "score-run/"),
        {"run_id": str(remote_env["run"].id)},
        format="json",
    )
    assert queued.status_code == status.HTTP_202_ACCEPTED, queued.content
    job_id = queued.json()["result"]["job_id"]
    assert RemoteEvalJob.objects.get(id=job_id).status == "queued"
