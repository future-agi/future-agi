from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import tempfile
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.models import HarnessDesignDocument, HostedHarnessJob
from simulate.services import harness_designs
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_conversation import enqueue_message
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.tests.test_hosted_harness_conversation import _payload


def _archive(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return raw.getvalue()


def _members(body: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        return {
            member.name: archive.extractfile(member).read()
            for member in archive.getmembers()
            if member.isfile()
        }


@pytest.mark.django_db
def test_continuing_a_parked_design_drops_the_previous_attempts_result(
    organization, monkeypatch
):
    # The design parked at its approval, then a later turn checkpointed the workspace with the
    # failed result it parked with. Continuing must ask the question again, not exit at once.
    parked, _ = create_hosted_job(
        organization, _payload(), idempotency_key="parked-design"
    )
    enqueue_message(parked, content="Design it", client_request_id="design-1")
    checkpoint = _archive(
        {
            "design.json": b'{"stage": "interview"}',
            ".futureagi-pending-question.json": b'{"question": "Approve?"}',
            ".futureagi-build-finished.json": b'{"status": "failed"}',
            "design-output/result.json": b'{"status": "failed"}',
            "world/world.sqlite": b"sqlite",
        }
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.load_workspace_archive",
        lambda conversation: checkpoint,
    )
    continued = HostedHarnessJob(
        organization=organization,
        payload={
            "metadata": {"design": {"name": "desk", "resume_from": str(parked.id)}}
        },
    )

    launch = harness_designs.design_launch_for(continued)

    uploads = dict(launch.uploads)
    restored = _members(uploads["/work/authoring.tar.gz"])
    assert sorted(restored) == [
        ".futureagi-pending-question.json",
        "design.json",
        "world/world.sqlite",
    ]
    assert restored["world/world.sqlite"] == b"sqlite"


@pytest.mark.django_db
def test_two_documents_with_one_name_are_refused(organization):
    documents = [
        HarnessDesignDocument.no_workspace_objects.create(
            organization=organization,
            name="policy.txt",
            content_type="text/plain",
            sha256=hashlib.sha256(body).hexdigest(),
            size=len(body),
            object_key=f"designs/{index}",
        )
        for index, body in enumerate(
            (b"returns within 30 days", b"returns within 14 days")
        )
    ]

    with pytest.raises(HostedHarnessError) as refused:
        harness_designs.design_payload(
            organization,
            name="Returns desk",
            requirements="",
            modality="chat",
            document_ids=[one.id for one in documents],
        )

    assert refused.value.code == "design_documents_duplicate_name"
    assert "policy.txt" in json.dumps(refused.value.as_dict())


@pytest.mark.django_db
def test_a_design_reports_drafting_and_waiting_until_it_is_approved(organization):
    from simulate.models import HostedHarnessConversationMessage as Message
    from simulate.services.harness_environment import annotate_for_list, status_for
    from simulate.services.harness_provider import serialize_job

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="phases")
    job.payload = {**job.payload, "metadata": {"design": {"name": "desk"}}}
    job.current_stage = harness_designs.AWAITING_REVIEW
    job.save(update_fields=["payload", "current_stage"])

    def phase():
        listed = annotate_for_list(
            HostedHarnessJob.no_workspace_objects.filter(pk=job.pk)
        ).get()
        job.refresh_from_db()
        detail = serialize_job(job)["status"]["stage"]
        assert status_for(listed) == status_for(job)
        return status_for(listed), detail

    assert phase() == ("awaiting_approval", "awaiting_approval")
    # Accepted, launch not started: the raw stage, which the chat is held back on.
    job.current_stage = harness_designs.PENDING_DISPATCH
    job.save(update_fields=["current_stage"])
    assert phase() == ("building", harness_designs.PENDING_DISPATCH)

    job.current_stage = "acquiring_source"
    job.save(update_fields=["current_stage"])
    conversation, _, _ = enqueue_message(
        job, content="Design it", client_request_id="d-1"
    )
    assert phase() == ("designing", "designing")

    def propose(sequence):
        question = Message.no_workspace_objects.create(
            conversation=conversation,
            sequence=sequence,
            role=Message.Role.ASSISTANT,
            kind=Message.Kind.QUESTION,
            state=Message.State.COMPLETED,
            content="Approve this design?",
            payload={"design_proposal": {"name": "desk"}},
        )
        conversation.blocking_input = {
            "message_id": str(question.id),
            "kind": "question_requested",
            "design_proposal": {"name": "desk"},
        }
        conversation.save(update_fields=["blocking_input"])
        return question

    asked = propose(100)
    assert phase() == ("awaiting_approval", "awaiting_approval")
    enqueue_message(
        job, content="Change something", client_request_id="d-2", reply_to=asked.id
    )
    assert phase() == ("designing", "designing")

    asked = propose(101)
    assert not harness_designs._was_approved(job)
    enqueue_message(
        job, content="Build this", client_request_id="d-3", reply_to=asked.id
    )
    assert phase() == ("building", "acquiring_source")
    assert harness_designs._was_approved(job)

    # A continuation of an approved design carries the approval; it has no reply of its own.
    continued, _ = create_hosted_job(
        organization, _payload(), idempotency_key="continued"
    )
    continued.payload = {
        **continued.payload,
        "metadata": {"design": {"name": "desk", "approved": True}},
    }
    continued.current_stage = "acquiring_source"
    continued.save(update_fields=["payload", "current_stage"])
    assert status_for(continued) == "building"

    job.state = HostedHarnessJob.State.FAILED
    job.save(update_fields=["state"])
    assert phase() == ("failed", "acquiring_source")


# --- what a finished design left in its output ------------------------------

# The limit the tests below run with, so an over-limit output stays a few MB.
_LIMIT = 1024 * 1024


def _over_limit() -> bytes:
    """An output whose one large file is far past the limit and packs to a few KB."""
    return _archive({"result.json": b"{}", "world/filler.bin": b"\0" * (4 * _LIMIT)})


def _truncated() -> bytes:
    """An output under the limit, cut short inside its last file's bytes."""
    body = _archive({"result.json": b"{}", "world/data.bin": os.urandom(_LIMIT // 4)})
    return body[:-100]


@pytest.fixture
def limit(monkeypatch):
    monkeypatch.setattr(harness_designs, "DESIGN_OUTPUT_MAX_BYTES", _LIMIT)
    return _LIMIT


@pytest.fixture
def scratch_root(tmp_path, monkeypatch):
    """The directory unpacked outputs are written under."""
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def unpacked(monkeypatch):
    """Each archive that reached the point of being written out."""
    calls = []
    extractall = tarfile.TarFile.extractall

    def spy(archive, *args, **kwargs):
        calls.append(archive)
        return extractall(archive, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "extractall", spy)
    return calls


class TestUnpackOutput:
    def test_a_design_output_is_unpacked(self, scratch_root, unpacked):
        body = _archive({"result.json": b"{}", "suite/suite.json": b"[]"})

        with harness_designs.unpack_output(body) as directory:
            assert (Path(directory) / "result.json").read_bytes() == b"{}"
            assert (Path(directory) / "suite" / "suite.json").read_bytes() == b"[]"

        assert len(unpacked) == 1
        assert not list(scratch_root.iterdir())

    def test_one_over_the_size_limit_is_refused_before_anything_is_written(
        self, limit, scratch_root, unpacked
    ):
        with pytest.raises(tarfile.TarError):
            harness_designs.unpack_output(_over_limit())

        assert unpacked == []
        assert not list(scratch_root.iterdir())

    def test_one_with_too_many_entries_is_refused_before_anything_is_written(
        self, scratch_root, unpacked, monkeypatch
    ):
        monkeypatch.setattr(harness_designs, "DESIGN_OUTPUT_MEMBERS_MAX", 3)
        body = _archive({f"world/{index}.json": b"{}" for index in range(4)})

        with pytest.raises(tarfile.TarError):
            harness_designs.unpack_output(body)

        assert unpacked == []
        assert not list(scratch_root.iterdir())

    @pytest.mark.parametrize(
        "body",
        [_truncated, lambda: _over_limit()[:-100], lambda: b"not a gzip"],
        ids=["truncated", "over-limit-truncated", "not-gzip"],
    )
    def test_an_unreadable_one_raises_and_leaves_nothing_behind(
        self, limit, scratch_root, body
    ):
        with pytest.raises((tarfile.TarError, OSError, EOFError, zlib.error)):
            harness_designs.unpack_output(body())

        assert not list(scratch_root.iterdir())


class _Provider:
    """A provider holding one finished design's sandbox until it is deleted."""

    name = "daytona"
    runtime_name = runtime_digest = None

    def __init__(self, sandbox):
        self.sandbox = sandbox
        self.deleted = []

    def get(self, *args, **kwargs):
        if self.deleted:
            raise SandboxNotFoundError("gone")
        return self.sandbox

    def delete(self, sandbox, **kwargs):
        self.deleted.append(sandbox)
        return True


@pytest.fixture
def finished_design(organization, monkeypatch):
    """Settle a design whose process exited 0, from a sandbox whose packed output is
    `body`: the settled job and attempt, what the sandbox was asked, and what the
    provider deleted."""
    from simulate.services import hosted_harness_gateway
    from simulate.tests.test_harness_compositions import _attempted, _gateway

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="finished")
    job.payload = {**job.payload, "metadata": {"design": {"name": "desk"}}}
    job.save(update_fields=["payload"])
    attempt = _attempted(job)
    monkeypatch.setattr(hosted_harness_gateway, "_read_harness_spend", lambda *a: None)
    monkeypatch.setattr(
        hosted_harness_gateway, "_read_harness_usage", lambda *a, **kw: None
    )

    def settle(body, *, exit_code=0):
        commands, downloaded = [], []

        class Files:
            def download_file_stream(self, path, timeout=None):
                downloaded.append(path)
                yield body

        def run(command, **kwargs):
            commands.append(command)
            return SimpleNamespace(exit_code=exit_code, result="")

        sandbox = SimpleNamespace(fs=Files(), process=SimpleNamespace(exec=run))
        provider = _Provider(sandbox)
        gateway = _gateway(provider)
        monkeypatch.setattr(gateway, "inspect", lambda attempt: {"exit_code": 0})
        monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **k: None)
        settled = gateway.reconcile_completed(attempt)
        attempt.refresh_from_db()
        return SimpleNamespace(
            job=settled,
            attempt=attempt,
            sandbox=sandbox,
            deleted=provider.deleted,
            commands=commands,
            downloaded=downloaded,
        )

    return settle


@pytest.mark.django_db
class TestFinishDesign:
    def test_a_normal_output_is_unpacked_and_read(self, finished_design, scratch_root):
        body = _archive({"result.json": b'{"status": "completed"}'})

        finished = finished_design(body)

        # Its result names no attempt, so reading it is what failed the design.
        assert finished.job.state == HostedHarnessJob.State.FAILED
        assert finished.job.failure["code"] == "design_attempt_mismatch"
        assert finished.downloaded == ["/tmp/design.tar.gz"]
        # The size of the packed output is checked in the sandbox before it is read.
        checked = f"-le {harness_designs.DESIGN_OUTPUT_MAX_BYTES} "
        assert checked in finished.commands[0]
        assert finished.deleted == [finished.sandbox]
        assert not list(scratch_root.iterdir())

    @pytest.mark.parametrize(
        "body",
        [_over_limit, lambda: _over_limit()[:-100], _truncated],
        ids=["over-limit", "over-limit-truncated", "truncated"],
    )
    def test_an_over_limit_or_unreadable_output_fails_the_design_and_ends_it(
        self, finished_design, limit, scratch_root, body
    ):
        finished = finished_design(body())

        assert finished.job.state == HostedHarnessJob.State.FAILED
        assert finished.job.failure["code"] == "design_result_missing"
        assert finished.job.terminal_at is not None
        assert finished.attempt.terminal_stage == "failed"
        assert finished.attempt.cleanup_verified_at is not None
        assert finished.deleted == [finished.sandbox]
        assert not list(scratch_root.iterdir())

    def test_an_output_streaming_past_the_limit_fails_the_design_and_ends_it(
        self, finished_design, limit, scratch_root
    ):
        # Larger than the size checked when it was packed: the read stops at the limit.
        finished = finished_design(b"\0" * (limit + 1))

        assert finished.downloaded == ["/tmp/design.tar.gz"]
        assert finished.job.state == HostedHarnessJob.State.FAILED
        assert finished.job.failure["code"] == "design_result_missing"
        assert finished.job.terminal_at is not None
        assert finished.attempt.terminal_stage == "failed"
        assert finished.attempt.cleanup_verified_at is not None
        assert finished.deleted == [finished.sandbox]
        assert not list(scratch_root.iterdir())

    def test_an_over_limit_output_is_never_downloaded(self, finished_design):
        from simulate.services.hosted_harness_gateway import (
            _ADAPTATION_TOO_LARGE_EXIT,
        )

        finished = finished_design(b"never read", exit_code=_ADAPTATION_TOO_LARGE_EXIT)

        assert finished.downloaded == []
        assert finished.job.state == HostedHarnessJob.State.FAILED
        assert finished.job.failure["code"] == "design_result_missing"
        assert finished.attempt.cleanup_verified_at is not None
        assert finished.deleted == [finished.sandbox]
