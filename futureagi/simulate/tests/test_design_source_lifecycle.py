import hashlib
import json
import os
import sqlite3
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.serializers.harness_release import (
    HarnessDesignRequestSerializer,
    HarnessReleaseCustomizeRequestSerializer,
)
from simulate.services import (
    harness_designs as designs,
)
from simulate.services import (
    harness_releases as releases,
)
from simulate.services import (
    harness_source_reviews as reviews,
)
from simulate.services import (
    harness_sources,
)
from simulate.services.harness_provider import HostedHarnessProvider, _metadata_for_read
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import guest_job_document
from simulate.tests.test_harness_designs import _archive
from simulate.tests.test_harness_versioning_backfill import (
    storage as _object_storage,  # noqa: F401
)


@pytest.fixture(autouse=True)
def _world_snapshot_present(monkeypatch):
    """Fixture environments have no world snapshot; the refusal has its own test."""
    monkeypatch.setattr(
        "simulate.services.harness_sources.world_snapshot_missing", lambda env: False
    )


@pytest.fixture
def alk_source_cli(monkeypatch):
    """Point this integration fixture at the stacked ALK interpreter and optional src/ checkout."""
    python = os.getenv("TEST_ALK_PYTHON")
    if not python:
        pytest.skip("Set TEST_ALK_PYTHON to run the platform and ALK integration.")
    env = {**os.environ, "PYTHONPATH": os.getenv("TEST_ALK_SRC", "")}

    def execute(payload):
        run = subprocess.run(
            [python, "-m", "fi.alk.studio.environment_sources"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        return json.loads(run.stdout)

    monkeypatch.setattr(harness_sources, "execute_source_request", execute)
    monkeypatch.setattr(harness_sources, "_schedule_staging_expiry", lambda key: None)


def _template(organization, fake, tmp_path):
    db = tmp_path / "world.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE orders(id TEXT PRIMARY KEY, amount INTEGER)")
    content = db.read_bytes()
    path = "world/world.sqlite"
    manifest = {
        "name": "desk",
        "schema_version": releases.ENVIRONMENT_RELEASE_SCHEMA,
        "files": [
            {
                "path": path,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        ],
    }
    manifest["digest"] = releases._release_digest(manifest)
    env = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        name="desk",
        manifest=manifest,
        digest=manifest["digest"],
        object_key="template/env",
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        name="desk-suite",
        environment=env,
        digest="sha256:" + "a" * 64,
        manifest={},
        object_key="template/suite",
        personas=[{"scenario_key": "inherited"}],
    )
    fake.objects["template/env"] = _archive(
        {path: content, "release.json": json.dumps(manifest).encode()}
    )
    fake.objects["template/suite"] = _archive({})
    return suite


def _request(user, workspace):
    return SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=workspace,
        headers={},
        build_absolute_uri=lambda path: "http://testserver/",
    )


@pytest.mark.django_db
def test_environment_file_survives_reload_through_repair_and_accept(
    user, workspace, request, settings, alk_source_cli
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from simulate.tests.test_harness_versioning_rollback import _built

    settings.HARNESS_VERSIONING_ENABLED = True
    request.getfixturevalue("_object_storage")
    req = _request(user, workspace)
    env = _built(user, workspace, "retained-source")
    version = env.environment_version
    version.documents["contract"]["data_schema"] = {
        "other": {"other_id": "INTEGER"},
        "orders": {"id": "TEXT", "amount": "INTEGER"},
    }
    version.save(update_fields=["documents"])
    selectors = {
        "expected_environment_version_id": str(version.id),
        "expected_draft": {"id": None, "revision": 0},
    }
    first = harness_sources.prepare_upload_import(
        env,
        SimpleUploadedFile("orders.csv", b"id,amount\n001,25\n"),
        purpose="seed_records",
        **selectors,
    )
    assert first["state"] == "needs_repair" and first["draft_digest"] == ""
    retained = reviews.get_review(req, first["import_ref"])
    repaired = harness_sources.reprepare_environment_import(
        req,
        env,
        {
            **selectors,
            "import_ref": retained["id"],
            "expected_revision": retained["revision"],
            "target_table": "orders",
            "idempotency_key": "repair",
        },
        selectors["expected_draft"],
    )
    assert repaired["state"] == "ready"
    preview = repaired["draft"]
    source_id = preview["sources"][0]["pin"]["source_id"]
    result = harness_sources.accept_source_import(
        req,
        env,
        import_ref=repaired["import_ref"],
        expected_revision=repaired["revision"],
        expected_draft_digest=repaired["draft_digest"],
        review={
            "record_reviews": [
                {
                    "source_id": source_id,
                    "visibility": "agent_visible",
                    "fields": [
                        item["mapping"]
                        for item in preview["proposals"]["field_mappings"]
                    ],
                }
            ]
        },
        **selectors,
    )
    assert result["accepted_revision"] == repaired["revision"]
    assert result["snapshot_digest"].startswith("sha256:")


def _create(request, key, *, customize=False, **kwargs):
    if customize:
        serializer = HarnessReleaseCustomizeRequestSerializer(
            data={
                "name": "Orders copy",
                "change": "",
                "idempotency_key": key,
                "suite_id": kwargs.pop("template_suite_id"),
                **kwargs,
            }
        )
    else:
        serializer = HarnessDesignRequestSerializer(
            data={
                "name": "Orders",
                "requirements": "Handle purchase inquiries",
                "idempotency_key": key,
                **kwargs,
            }
        )
    serializer.is_valid(raise_exception=True)
    request.validated_data = serializer.validated_data
    provider = HostedHarnessProvider()
    response = (provider.create_customization if customize else provider.create_design)(
        request
    )
    assert response.status_code == 202, response.data
    return HostedHarnessJob.no_workspace_objects.get(idempotency_key=key)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("kinds", "reviewed"),
    [(["audio/wav"], False), (["audio/wav", "text/plain"], True)],
)
def test_audio_only_upload_skips_source_review(
    kinds, reviewed, user, workspace, monkeypatch
):
    from simulate.models import HarnessDesignDocument

    submitted = []
    monkeypatch.setattr(
        HostedHarnessProvider,
        "_submit_design",
        lambda self, request, organization, payload, key: (
            submitted.append(payload) or SimpleNamespace(status_code=202)
        ),
    )
    documents = [
        HarnessDesignDocument.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            name=f"file{index}",
            content_type=kind,
            sha256="0" * 64,
            size=1,
            object_key=f"designs/{index}",
        )
        for index, kind in enumerate(kinds)
    ]
    request = _request(user, workspace)
    serializer = HarnessDesignRequestSerializer(
        data={
            "name": "Orders",
            "requirements": "r",
            "idempotency_key": f"audio-{reviewed}",
            "document_ids": [str(one.id) for one in documents],
        }
    )
    serializer.is_valid(raise_exception=True)
    request.validated_data = serializer.validated_data
    assert HostedHarnessProvider().create_design(request).status_code == 202
    metadata = submitted[0]["metadata"]
    assert ("design_source_selection" in metadata) is reviewed
    assert {one["id"] for one in metadata["design"]["documents"]} == {
        str(one.id) for one in documents
    }


@pytest.mark.django_db
@pytest.mark.parametrize("templated", [False, True])
def test_source_free_design_starts_directly(
    templated, user, workspace, request, tmp_path, monkeypatch
):
    launches = []
    storage = request.getfixturevalue("_object_storage")
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda org: None
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launches.append(args[0]),
    )
    template = (
        {"template_suite_id": _template(user.organization, storage, tmp_path).id}
        if templated
        else {}
    )
    job = _create(_request(user, workspace), "source-free", **template)
    assert launches == [str(job.id)]
    launch = designs.design_launch_for(job)
    assert designs.PRIVATE_SNAPSHOT not in dict(launch.uploads)
    assert (
        launch.guest_metadata(job.payload["metadata"], "attempt")["design"][
            "attempt_id"
        ]
        == "attempt"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("templated", "uploads", "kb", "customize"),
    [
        (False, True, False, False),
        (False, False, True, False),
        (False, True, True, False),
        (True, True, True, False),
        (True, True, False, True),
        (True, False, True, True),
        (True, True, True, True),
    ],
)
def test_review_then_dispatch_one_design(
    customize,
    templated,
    uploads,
    kb,
    user,
    workspace,
    request,
    tmp_path,
    monkeypatch,
    alk_source_cli,
    django_capture_on_commit_callbacks,
):
    storage = request.getfixturevalue("_object_storage")
    request = _request(user, workspace)
    selection = {"document_ids": [], "knowledge_base": []}
    if uploads:
        doc = designs.store_design_document(
            user.organization,
            workspace,
            user,
            name="orders.csv",
            body=b"id,amount\n001,25\n",
        )
        selection["document_ids"] = [str(doc.id)]
    if kb:
        collection = KnowledgeBaseFile.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            name="FAQ",
            status=StatusType.COMPLETED.value,
        )
        file = Files.no_workspace_objects.create(
            name="terms.txt", status=StatusType.COMPLETED.value
        )
        collection.files.add(file)
        storage.objects[f"knowledge-base/{collection.id}/{file.id}.txt"] = (
            b"PRIVATE_TERMS_SENTINEL"
        )
        selection["knowledge_base"] = [
            {
                "kind": "knowledge_base",
                "kb_id": str(collection.id),
                "file_ids": [str(file.id)],
            }
        ]
    launches, usage = [], []
    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running",
        lambda job_id: False,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launches.append(args[0]),
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring",
        lambda org: usage.append(org),
    )
    template = (
        {"template_suite_id": _template(user.organization, storage, tmp_path).id}
        if templated
        else {}
    )
    launch_for = (
        releases.customization_launch_for if customize else designs.design_launch_for
    )
    job = _create(
        request, "sourced", customize=customize, source_selection=selection, **template
    )
    assert (
        _create(
            request,
            "sourced",
            customize=customize,
            source_selection=selection,
            **template,
        ).id
        == job.id
    )
    assert not launches and not usage and not job.attempts.exists()
    assert job.current_stage == designs.AWAITING_REVIEW
    with pytest.raises(HostedHarnessError, match="Accept"):
        launch_for(job)
    ref = job.payload["metadata"]["source_review_id"]
    review = reviews.get_review(request, ref)
    assert review["state"] == "ready", review
    assert "PRIVATE_TERMS_SENTINEL" not in json.dumps(review, default=str)
    preview = review["preview"]
    if kb:
        kb_source = next(
            s for s in preview["sources"] if s["origin"]["kind"] == "knowledge_base"
        )
        assert kb_source["filename"] == "terms.txt"
        assert kb_source["origin"]["kb_id"] == str(collection.id)
        assert kb_source["statements"][0]["page"] == 1
    assert review["scope"]["schema_digest"] == reviews.schema_digest(
        preview["destination_schema"]
    )
    decisions = {"record_reviews": [], "reference_reviews": []}
    for source in preview["sources"]:
        key = source["pin"]["source_id"]
        decision = {"source_id": key, "visibility": "agent_visible"}
        if source["pin"]["role"] == "seed_records":
            decision["fields"] = [
                p["mapping"]
                for p in preview["proposals"]["field_mappings"]
                if p["source_id"] == key
            ]
            decisions["record_reviews"].append(decision)
        else:
            decisions["reference_reviews"].append(decision)
    args = {
        "expected_revision": review["revision"],
        "expected_draft_digest": review["draft_digest"],
        "expected_schema_digest": review["scope"]["schema_digest"],
        "decisions": decisions,
        "idempotency_key": "accept",
    }
    with pytest.raises(HostedHarnessError):
        reviews.accept_review(request, ref, **{**args, "expected_revision": 0})
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            reviews.accept_review(request, ref, **args)
    job.refresh_from_db()
    assert launches == [str(job.id)] and len(usage) == 1
    launch = launch_for(job)
    assert (
        "--reviewed-snapshot" in launch.command
        and "chmod 0600" in launch.prepare_command
    )
    assert designs.DOCUMENTS_ARCHIVE not in dict(launch.uploads)
    snapshot = json.loads(dict(launch.uploads)[designs.PRIVATE_SNAPSHOT])
    assert snapshot["data"]["snapshot_digest"] == launch.receipt["snapshot_digest"]
    public = _metadata_for_read(job)
    assert "design_source_pin" not in public and "design_source_selection" not in public
    guest = launch.guest_metadata(guest_job_document(job.payload)["metadata"], uuid4())
    assert "source_review_receipt" not in guest and "documents" not in guest["design"]
    private = launch.controller_job({"metadata": guest})["metadata"]
    assert private["source_review_receipt"]["review_id"] == ref
    assert len(private["design"]["documents"]) == len(selection["document_ids"])
    assert designs.PRIVATE_CONTROLLER_JOB in launch.command
    assert designs.PRIVATE_CONTROLLER_JOB in launch.prepare_command
    assert guest["design"]["attempt_id"] and "design_source_pin" not in guest
    assert "source_review_receipt" not in job.payload["metadata"]
    assert "documents" not in public["design"]
    with pytest.raises(HostedHarnessError, match="another design"):
        designs._review_owner(
            HostedHarnessJob(
                organization=user.organization,
                workspace=workspace,
                payload={"metadata": {"design": {"name": "other"}}},
            ),
            job.payload["metadata"]["design_source_pin"],
        )
    if uploads and kb and (not templated or customize):
        from simulate.services.harness_capacity import SandboxCapacity
        from simulate.services.hosted_harness_gateway import HostedHarnessGateway
        from simulate.tests.test_hosted_harness_gateway import _Daytona

        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = _Daytona()
        gateway.snapshot = "alk-hosted-v1"
        gateway.snapshot_digest = "sha256:" + "b" * 64
        monkeypatch.setattr(
            "simulate.services.harness_capacity.configured_capacity",
            lambda *args, **kwargs: SandboxCapacity("selected", 6, 12288, 20, 1),
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            lambda: {},
        )
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
        files = gateway.client.sandbox.fs.uploads
        private_job = json.loads(files[designs.PRIVATE_CONTROLLER_JOB])
        shared_job = json.loads(files["/work/job.json"])
        assert private_job["metadata"]["source_review_receipt"]["review_id"] == ref
        assert str(doc.id) not in json.dumps(shared_job)
        assert shared_job["metadata"]["design"]["attempt_id"] == str(attempt.id)
        assert (
            files[designs.PRIVATE_SNAPSHOT]
            == dict(launch.uploads)[designs.PRIVATE_SNAPSHOT]
        )
        assert designs.DOCUMENTS_ARCHIVE not in files
        assert any(
            f"chmod 0600 {designs.PRIVATE_SNAPSHOT} {designs.PRIVATE_CONTROLLER_JOB}"
            in cmd
            for cmd in gateway.client.sandbox.process.exec_calls
        )
        if customize:
            assert shared_job["metadata"]["customization"]["source"]["suite_id"] == str(
                template["template_suite_id"]
            )
            # A retry/continued copy reloads the same accepted snapshot.
            repeated = launch_for(job)
            assert repeated.receipt == launch.receipt
            assert (
                dict(repeated.uploads)[designs.PRIVATE_SNAPSHOT]
                == dict(launch.uploads)[designs.PRIVATE_SNAPSHOT]
            )
            return
        job.state = HostedHarnessJob.State.FAILED
        job.failure = {"code": "design_waiting"}
        job.save(update_fields=["state", "failure"])
        from simulate.models import HostedHarnessConversation
        from simulate.services.hosted_harness import create_hosted_job

        HostedHarnessConversation.no_workspace_objects.filter(job=job).update(
            latest_workspace_object_key="checkpoints/held"
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_conversation.load_workspace_archive",
            lambda _: _archive({"design.json": b"{}"}),
        )
        resumed, _ = create_hosted_job(
            user.organization,
            designs.continued_payload(user.organization, job),
            idempotency_key="continued",
            workspace=workspace,
        )
        next_launch = designs.design_launch_for(resumed)
        assert (
            json.loads(dict(next_launch.uploads)[designs.PRIVATE_SNAPSHOT]) == snapshot
        )
        assert next_launch.receipt == launch.receipt
        assert (
            next_launch.guest_metadata(
                guest_job_document(resumed.payload)["metadata"], "next"
            )["design"]["attempt_id"]
            != guest["design"]["attempt_id"]
        )


@pytest.mark.django_db
def test_schema_repair_supersedes_only_its_own_design_review(
    user, workspace, request, monkeypatch, alk_source_cli
):
    request.getfixturevalue("_object_storage")
    api = _request(user, workspace)
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *a, **kw: pytest.fail("unaccepted design started"),
    )
    document = designs.store_design_document(
        user.organization,
        workspace,
        user,
        name="sample.csv",
        body=b"id,amount\n001,4\n002,pending\n",
    )
    selection = {"document_ids": [str(document.id)], "knowledge_base": []}
    job = _create(api, "ambiguous", source_selection=selection)
    original = reviews.get_review(api, job.payload["metadata"]["source_review_id"])
    assert original["state"] == "needs_repair"
    repair = {
        "source_id": original["preview"]["sources"][0]["pin"]["source_id"],
        "text_fields": ["amount"],
    }
    updated = reviews.create_review(
        api,
        scope=original["scope"],
        **selection,
        schema_repairs=[repair],
        idempotency_key="fixed",
    )
    assert updated["state"] == "ready" and updated["id"] != original["id"]
    job.refresh_from_db()
    assert job.payload["metadata"]["source_review_id"] == updated["id"]
    with pytest.raises(HostedHarnessError) as exc:
        reviews.accept_review(
            api,
            original["id"],
            expected_revision=original["revision"],
            expected_draft_digest=original["draft_digest"],
            expected_schema_digest=original["scope"]["schema_digest"],
            decisions={},
            idempotency_key="stale",
        )
    assert exc.value.code == "source_review_stale"


@pytest.mark.django_db
def test_stale_attempt_cannot_finish_current_design(
    user, workspace, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda org: None
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args: None,
    )
    job = _create(_request(user, workspace), "attempts")
    job.current_attempt_number = 2
    job.save(update_fields=["current_attempt_number"])
    stale = SimpleNamespace(id=uuid4(), job_id=job.id, attempt_number=1)
    assert designs.complete_design(stale, tmp_path).terminal_at is None
    active = SimpleNamespace(id=uuid4(), job_id=job.id, attempt_number=2)
    (tmp_path / "result.json").write_text(
        json.dumps({"status": "completed", "attempt_id": str(stale.id)})
    )
    monkeypatch.setattr(
        designs,
        "register_release",
        lambda *args, **kwargs: pytest.fail("Stale output registered"),
    )
    finished = designs.complete_design(active, tmp_path)
    assert finished.failure["code"] == "design_attempt_mismatch"


@pytest.mark.django_db
def test_dispatch_failure_can_retry_without_duplicate_start(
    user, workspace, monkeypatch
):
    from simulate.services.hosted_harness import create_hosted_job

    payload = designs.design_payload(
        user.organization, name="desk", requirements="", modality="chat"
    )
    job, _ = create_hosted_job(
        user.organization, payload, idempotency_key="dispatch", workspace=workspace
    )
    job.current_stage = designs.PENDING_DISPATCH
    job.save(update_fields=["current_stage"])
    calls = []

    def start(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            raise ConnectionError()

    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running",
        lambda job_id: False,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow", start
    )
    with pytest.raises(HostedHarnessError) as exc:
        designs.dispatch_reviewed_design(job.id, "http://testserver")
    assert exc.value.retryable
    job.refresh_from_db()
    assert job.current_stage == designs.PENDING_DISPATCH
    for _ in range(2):
        designs.dispatch_reviewed_design(job.id, "http://testserver")
    assert len(calls) == 2 and calls[0] == calls[1]
    # With no run of its workflow open, an approval may replay a closed one.
    assert calls[0][1]["allow_completed_replay"] is True


def _approved_again_after_attempts(user, workspace, key):
    """A build approved again, waiting to start, after it ran two attempts."""
    from simulate.services.hosted_harness import create_hosted_job

    payload = designs.design_payload(
        user.organization, name="desk", requirements="", modality="chat"
    )
    job, _ = create_hosted_job(
        user.organization, payload, idempotency_key=key, workspace=workspace
    )
    job.current_stage = designs.PENDING_DISPATCH
    job.current_attempt_number = 2
    job.save(update_fields=["current_stage", "current_attempt_number"])
    return job


@pytest.mark.django_db
def test_a_build_approved_again_after_attempts_is_dispatched_once(
    user, workspace, monkeypatch
):
    job = _approved_again_after_attempts(user, workspace, "again")
    asked, calls = [], []
    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running",
        lambda job_id: asked.append(job_id) or False,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    for _ in range(2):
        designs.dispatch_reviewed_design(job.id, "http://testserver")

    # Started once, as a replay of the build's own workflow, after asking whether
    # its previous run had returned.
    assert len(calls) == 1
    assert calls[0][0][0] == str(job.id)
    assert calls[0][1]["allow_completed_replay"] is True
    assert asked == [str(job.id)]
    job.refresh_from_db()
    assert job.current_stage == "queued"


def _still_running(job_id):
    return True


def _temporal_down(job_id):
    raise RuntimeError("temporal down")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("running", "status", "code"),
    [
        (_still_running, 409, "build_still_stopping"),
        (_temporal_down, 503, "scheduler_unavailable"),
    ],
)
def test_a_build_approved_again_waits_for_its_previous_workflow(
    user, workspace, monkeypatch, running, status, code
):
    job = _approved_again_after_attempts(user, workspace, f"wait-{status}")
    calls = []
    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running", running
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    with pytest.raises(HostedHarnessError) as exc:
        designs.dispatch_reviewed_design(job.id, "http://testserver")

    assert exc.value.code == code
    assert exc.value.status_code == status
    assert calls == []
    job.refresh_from_db()
    # Still waiting to start, so the approval is dispatched once the run returns.
    assert job.current_stage == designs.PENDING_DISPATCH


@pytest.mark.django_db
def test_recovery_dispatches_a_build_approved_again_after_attempts(
    user, workspace, monkeypatch
):
    job = _approved_again_after_attempts(user, workspace, "recover")
    calls = []
    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running",
        lambda job_id: False,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    designs.recover_reviewed_designs("http://testserver")

    assert [args[0] for args, _ in calls] == [str(job.id)]
    job.refresh_from_db()
    assert job.current_stage == "queued"


@pytest.mark.django_db
def test_a_build_whose_workflow_closed_before_any_attempt_is_started_again(
    user, workspace, monkeypatch
):
    from simulate.services.hosted_harness import create_hosted_job

    payload = designs.design_payload(
        user.organization, name="desk", requirements="", modality="chat"
    )
    job, _ = create_hosted_job(
        user.organization, payload, idempotency_key="no-attempt", workspace=workspace
    )
    # Approved again after its earlier gateway workflow ran and closed without
    # registering an attempt, as when the build is stopped before its first one.
    job.current_stage = designs.PENDING_DISPATCH
    job.save(update_fields=["current_stage"])
    assert job.current_attempt_number == 0
    asked, calls = [], []
    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running",
        lambda job_id: asked.append(job_id) or False,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    designs.dispatch_reviewed_design(job.id, "http://testserver")

    # Temporal is asked even with no attempt on record, and the start may replay
    # the closed run, so the approval launches the build rather than being refused.
    assert asked == [str(job.id)]
    assert len(calls) == 1
    assert calls[0][0][0] == str(job.id)
    assert calls[0][1]["allow_completed_replay"] is True
    job.refresh_from_db()
    assert job.current_stage == "queued"


@pytest.mark.django_db
@pytest.mark.parametrize("wrong", ["environment", "suite", "both"])
def test_wrong_release_source_pointer_creates_no_objects_or_rows(
    wrong, organization, tmp_path, monkeypatch
):
    pin = {"id": "accepted", "digest": "sha256:" + "f" * 64}

    def write_manifest(directory, filename, schema, files, **fields):
        directory.mkdir()
        manifest = {"schema_version": schema, "name": "desk", "files": [], **fields}
        for name, data in files.items():
            content = json.dumps(data).encode()
            (directory / name).write_bytes(content)
            manifest["files"].append(
                {
                    "path": name,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        manifest["digest"] = releases._release_digest(manifest)
        (directory / filename).write_text(json.dumps(manifest))
        return manifest["digest"]

    env_dir, suite_dir = tmp_path / "environment", tmp_path / "suite"
    env = write_manifest(
        env_dir,
        "release.json",
        releases.ENVIRONMENT_RELEASE_SCHEMA,
        {},
        metadata={} if wrong in ("environment", "both") else {"reviewed_source": pin},
    )
    suite = write_manifest(
        suite_dir,
        "suite.json",
        releases.SUITE_RELEASE_SCHEMA,
        {
            "provision.json": {"personas": []},
            "proofs.json": {"runtime": {"engine": "postgres"}},
        },
        environment={"digest": env},
        scenarios=[],
        metadata={} if wrong in ("suite", "both") else {"reviewed_source": pin},
    )
    monkeypatch.setattr(
        releases,
        "_upload",
        lambda *args: pytest.fail("Release upload before pin verification"),
    )
    with pytest.raises(HostedHarnessError) as refused:
        releases.register_release(
            env_dir,
            suite_dir,
            organization=organization,
            expected_design={"source": pin, "digests": (env, suite)},
        )
    assert refused.value.code == "source_snapshot_changed"
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(digest=suite).exists()


@pytest.mark.django_db
def test_existing_reference_can_be_accepted_after_text_redaction(
    user, workspace, request, settings, alk_source_cli
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from simulate.tests.test_harness_versioning_rollback import _built

    settings.HARNESS_VERSIONING_ENABLED = True
    request.getfixturevalue("_object_storage")
    req = _request(user, workspace)
    env = _built(user, workspace, "reference-redaction")
    selectors = {
        "expected_environment_version_id": str(env.environment_version_id),
        "expected_draft": {"id": None, "revision": 0},
    }
    prepared = harness_sources.prepare_upload_import(
        env,
        SimpleUploadedFile("support.txt", b"Escalate returns to support@example.com."),
        purpose="reference",
        **selectors,
    )
    assert prepared["state"] == "needs_repair"
    source_id = prepared["draft"]["sources"][0]["pin"]["source_id"]
    repaired = reviews.reprepare_review(
        req,
        prepared["import_ref"],
        expected_revision=prepared["revision"],
        idempotency_key="redact",
        redact_text_sources=[source_id],
    )
    assert repaired["state"] == "ready"
    assert "support@example.com" not in json.dumps(repaired["preview"])
    result = harness_sources.accept_source_import(
        req,
        env,
        import_ref=repaired["id"],
        expected_revision=repaired["revision"],
        expected_draft_digest=repaired["draft_digest"],
        review={
            "reference_reviews": [
                {
                    "source_id": source_id,
                    "audience": {"tested_agent": True, "participant_ids": []},
                }
            ]
        },
        **selectors,
    )
    assert result["accepted_revision"] == repaired["revision"]


def test_schema_repairs_accumulate_across_reprepares():
    # Choosing the identity column after "treat as text" kept re-asking the text question.
    text = [{"source_id": "orders", "text_fields": ["2026-07-14", "2026-07-15"]}]
    identity = [{"source_id": "orders", "identity_fields": ["order_id"]}]

    merged = reviews._merged_repairs(text, identity)

    assert merged == [
        {
            "source_id": "orders",
            "text_fields": ["2026-07-14", "2026-07-15"],
            "identity_fields": ["order_id"],
        }
    ]
    assert reviews._merged_repairs(merged, []) == merged
    assert reviews._merged_repairs(
        merged, [{"source_id": "orders", "text_fields": ["2026-07-15", "notes"]}]
    )[0]["text_fields"] == ["2026-07-14", "2026-07-15", "notes"]


def test_reprepare_accepts_keeping_text_personal_data_as_one_repair():
    from simulate.serializers.harness_source_review import (
        HarnessSourceReviewReprepareSerializer as Reprepare,
    )

    base = {"expected_revision": 2, "idempotency_key": "k"}
    assert Reprepare(data={**base, "keep_text_sources": ["p"]}).is_valid()
    both = Reprepare(
        data={**base, "keep_text_sources": ["p"], "redact_text_sources": ["p"]}
    )
    assert not both.is_valid()


def test_reprepare_takes_every_text_choice_and_field_mapping_in_one_request():
    from simulate.serializers.harness_source_review import (
        HarnessSourceReviewReprepareSerializer as Reprepare,
    )

    base = {"expected_revision": 2, "idempotency_key": "k"}
    repair = [{"source_id": "orders", "identity_fields": ["order_id"]}]
    assert Reprepare(
        data={
            **base,
            "keep_text_sources": ["a"],
            "synthetic_text_sources": ["b"],
            "redact_text_sources": ["c"],
            "schema_repairs": repair,
        }
    ).is_valid()
    assert not Reprepare(
        data={**base, "target_table": "orders", "keep_text_sources": ["a"]}
    ).is_valid()
    assert not Reprepare(data=base).is_valid()


@pytest.mark.django_db
def test_existing_reference_can_keep_text_personal_data_with_consent(
    user, workspace, request, settings, alk_source_cli
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from simulate.tests.test_harness_versioning_rollback import _built

    settings.HARNESS_VERSIONING_ENABLED = True
    request.getfixturevalue("_object_storage")
    req = _request(user, workspace)
    env = _built(user, workspace, "reference-keep")
    selectors = {
        "expected_environment_version_id": str(env.environment_version_id),
        "expected_draft": {"id": None, "revision": 0},
    }
    prepared = harness_sources.prepare_upload_import(
        env,
        SimpleUploadedFile("support.txt", b"Escalate returns to support@example.com."),
        purpose="reference",
        **selectors,
    )
    source_id = prepared["draft"]["sources"][0]["pin"]["source_id"]
    kept = reviews.reprepare_review(
        req,
        prepared["import_ref"],
        expected_revision=prepared["revision"],
        idempotency_key="keep",
        keep_text_sources=[source_id],
    )
    assert kept["state"] == "ready"
    assert "support@example.com" in json.dumps(kept["preview"])
    harness_sources.accept_source_import(
        req,
        env,
        import_ref=kept["id"],
        expected_revision=kept["revision"],
        expected_draft_digest=kept["draft_digest"],
        review={
            "reference_reviews": [
                {
                    "source_id": source_id,
                    "audience": {"tested_agent": True, "participant_ids": []},
                }
            ]
        },
        **selectors,
    )
    consent = reviews.HarnessSourceReview.objects.get(id=kept["id"]).receipt[
        "personal_data_kept"
    ]
    assert consent["source_ids"] == [source_id]
    assert consent["accepted_by"] == str(user.id)
    accepted = reviews.HarnessSourceReview.objects.get(id=kept["id"]).preview
    assert accepted["sources"][0]["personal_data_mode"] == "keep"


def _pdf(text: str) -> bytes:
    import io

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            )
        }
    )
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(content)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.django_db
def test_accepted_policy_rule_is_titled_and_recorded(
    user, workspace, request, settings, alk_source_cli
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from simulate.tests.test_harness_versioning_rollback import _built

    settings.HARNESS_VERSIONING_ENABLED = True
    request.getfixturevalue("_object_storage")
    req = _request(user, workspace)
    env = _built(user, workspace, "policy-rule")
    selectors = {
        "expected_environment_version_id": str(env.environment_version_id),
        "expected_draft": {"id": None, "revision": 0},
    }
    prepared = harness_sources.prepare_upload_import(
        env,
        SimpleUploadedFile(
            "refunds.pdf", _pdf('Refund responses must contain "approved".')
        ),
        purpose="policy",
        **selectors,
    )
    [rule] = prepared["draft"]["proposals"]["policy_rules"]
    assert rule["title"] == "Responses must include “approved”"
    source_id = prepared["draft"]["sources"][0]["pin"]["source_id"]
    harness_sources.accept_source_import(
        req,
        env,
        import_ref=prepared["import_ref"],
        expected_revision=prepared["revision"],
        expected_draft_digest=prepared["draft_digest"],
        review={
            "policy_reviews": [
                {
                    "source_id": source_id,
                    "audience": {"tested_agent": True, "participant_ids": []},
                    "rules": [{"proposal": rule, "decision": "accepted"}],
                }
            ]
        },
        **selectors,
    )
    source = reviews.HarnessSourceReview.objects.get(id=prepared["import_ref"]).preview[
        "sources"
    ][0]
    assert source["accepted_rule_ids"] == [rule["rule_id"]]

    from simulate.services.harness_versioning.review import draft_review

    env.refresh_from_db()
    [manifest] = [
        change
        for change in draft_review(env)["changes"]
        if change["key"] == "sources/manifest.json"
    ]
    assert manifest["summary"] == "Add sources: refunds.pdf"
    assert manifest["source_changes"] == [
        {
            "source_id": source_id,
            "action": "added",
            "filename": "refunds.pdf",
            "role": "policy",
            "rows": None,
            "rules": ["Responses must include “approved”"],
        }
    ]


@pytest.mark.django_db
def test_custom_copy_uses_approved_policy_without_changing_source(
    user,
    workspace,
    request,
    tmp_path,
    monkeypatch,
    alk_source_cli,
    django_capture_on_commit_callbacks,
):
    storage = request.getfixturevalue("_object_storage")
    req = _request(user, workspace)
    suite = _template(user.organization, storage, tmp_path)
    original = (suite.digest, suite.environment.digest, dict(storage.objects))
    doc = designs.store_design_document(
        user.organization,
        workspace,
        user,
        name="refunds.pdf",
        body=_pdf('Refund responses must contain "approved".'),
    )
    launched = []
    monkeypatch.setattr(
        "simulate.temporal.client.hosted_harness_gateway_workflow_running",
        lambda job_id: False,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launched.append(args[0]),
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda *_: None
    )
    job = _create(
        req,
        "policy-copy",
        customize=True,
        template_suite_id=suite.id,
        source_selection={
            "document_ids": [str(doc.id)],
            "document_purposes": {str(doc.id): "policy"},
        },
    )
    ref = job.payload["metadata"]["source_review_id"]
    review = reviews.get_review(req, ref)
    assert review["state"] == "ready", review
    [rule] = review["preview"]["proposals"]["policy_rules"]
    source_id = review["preview"]["sources"][0]["pin"]["source_id"]
    assert not launched
    with django_capture_on_commit_callbacks(execute=True):
        reviews.accept_review(
            req,
            ref,
            expected_revision=review["revision"],
            expected_draft_digest=review["draft_digest"],
            expected_schema_digest=review["scope"]["schema_digest"],
            idempotency_key="approve-policy",
            decisions={
                "policy_reviews": [
                    {
                        "source_id": source_id,
                        "visibility": "agent_visible",
                        "rules": [{"proposal": rule, "decision": "accepted"}],
                    }
                ]
            },
        )
    job.refresh_from_db()
    assert launched == [str(job.id)]
    launch = releases.customization_launch_for(job)
    raw = dict(launch.uploads)[designs.PRIVATE_SNAPSHOT]
    assert rule["rule_id"] in raw.decode()
    assert source_id in raw.decode()
    assert designs._expected_design(job, {})["source"] == {
        "id": job.payload["metadata"]["design_source_pin"]["id"],
        "digest": job.payload["metadata"]["design_source_pin"]["digest"],
    }
    suite.refresh_from_db()
    suite.environment.refresh_from_db()
    assert (suite.digest, suite.environment.digest) == original[:2]
    for key, body in original[2].items():
        assert storage.objects[key] == body
    # An altered approval cannot be used to launch or register this copy.
    job.payload["metadata"]["design_source_pin"]["digest"] = "sha256:" + "f" * 64
    with pytest.raises(HostedHarnessError):
        releases.customization_launch_for(job)
    with pytest.raises(HostedHarnessError):
        designs._expected_design(job, {})
