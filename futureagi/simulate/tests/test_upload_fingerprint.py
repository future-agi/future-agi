"""The fingerprint of an upload: the kit's, kept with the upload and on its versions."""

import hashlib
import io
import tarfile
import time
import uuid
import zipfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from urllib.parse import quote

import pytest
import urllib3
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.utils import timezone
from minio import Minio
from minio.error import S3Error
from rest_framework.test import APIClient
from structlog.testing import capture_logs
from urllib3.exceptions import MaxRetryError, ReadTimeoutError

from simulate.models import (
    AgentDefinition,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services import harness_agent_versions
from simulate.services.agent_connect import connect_agent
from simulate.services.agent_fix_agents import VersionedSourceAgent
from simulate.services.agent_versions import (
    credentials_version,
    upload_version,
)
from simulate.services.harness_agent_changes import change_agent_source
from simulate.services.harness_agent_versions import (
    create_agent_version,
    fill_agent_pin,
    uploaded_fingerprint,
)
from simulate.services.harness_source_zip import unpack_source_zip
from simulate.services.harness_versioning.backfill import effective_runtime
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    _source_object_key,
    store_source_archive,
    stored_upload_fingerprint,
    stored_upload_name,
)
from simulate.tests.test_harness_agent_creation import (
    VALUES,
    _body,
    _job,
    _post,
)
from simulate.tests.test_harness_agent_creation import gates as gates  # noqa: F401
from simulate.tests.test_harness_agent_source_api import _archive, _environment
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
    _legacy,
)
from tfc.utils import storage_client

pytestmark = pytest.mark.django_db

Trigger = HarnessAgentVersionRuntime.Trigger

# Every kind of member the kit treats in its own way. Hashed with the kit's own
# ``fi.alk.harness.provision.source_fingerprint`` (kit dev 7ffb222c4) on the unpacked
# archive: change the value only with one the kit computed.
KIT_FILES = {
    "agent.py": b"print(1)\n",
    "a/b.py": b"x",
    "a.py": b"y",
    "a-b/c.py": b"z",
    "Z.md": b"",
    "pkg/__pycache__/m.pyc": b"q",
    ".git/config": b"g",
    "node_modules/x.js": b"n",
    ".env.example": b"K=1",
    "._agent.py": b"\x00\x05\x16\x07rest",
    "._real.txt": b"hello",
    "dir with space/é中.txt": b"u",
    "run.sh": b"#!/bin/sh\n",
    "build/out.js": b"b",
    "deep/" * 40 + "f.txt": b"d",
    "bin.dat": bytes(range(256)) * 9000,
}
KIT_FINGERPRINT = "64ca6bbe1c0c512714856c1b429c9dcafb8e581a670ba2909de6014aced10080"
# Names that are nearly ones the kit leaves out, and a name it must not rewrite.
NEAR_FILES = {
    ".gitignore": b"*.log\n",
    ".gitattributes": b"* text\n",
    ".github/ci.yml": b"on: push\n",
    "Node_Modules/x.js": b"n",
    ".Venv/x.py": b"v",
    "venv/y.py": b"y",
    "notes/.venv": b"a file",
    "cafe\u0301.txt": b"nfd",
    "pkg/._data.bin": b"\x00\x05\x16\x07rest",
    "pkg/._three.bin": b"\x00\x05\x16",
    "pkg/data.bin": b"\x00\x05\x16\x07rest",
}
NEAR_FINGERPRINT = "696e40c3548c449437d95d67f171aa596ce10fc8a4e55f0f35f902a6cf4eccc0"
AGENT = {"agent.py": b"print('agent')"}
OTHER = {"agent.py": b"print('another agent')"}


class _Body(io.BytesIO):
    def release_conn(self):
        pass


class _Uploads:
    def __init__(self):
        self.objects = {}
        self.metadata = {}
        self.down = None
        # How many transactions were open at each read.
        self.asked = []

    def bucket_exists(self, _bucket):
        return True

    def put_object(
        self, bucket_name, object_name, data, length, content_type=None, metadata=None
    ):
        self.objects[object_name] = data.read(length)
        self.metadata[object_name] = dict(metadata or {})

    def get_object(self, _bucket, object_name):
        self._reach(object_name)
        return _Body(self.objects[object_name])

    def stat_object(self, _bucket, object_name):
        self.asked.append(len(connection.savepoint_ids))
        self._reach(object_name)
        return SimpleNamespace(
            size=len(self.objects[object_name]),
            metadata={
                f"X-Amz-Meta-{name.title()}": value
                for name, value in self.metadata[object_name].items()
            },
        )

    def _reach(self, object_name):
        if self.down is not None:
            raise self.down
        if object_name not in self.objects:
            raise S3Error(Mock(), "NoSuchKey", "missing", object_name, "req", "host")


@pytest.fixture(autouse=True)
def uploads(monkeypatch):
    fake = _Uploads()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


def _upload(organization, files):
    return store_source_archive(
        organization,
        [io.BytesIO(data) for data in files.values()],
        list(files),
        "folder",
    )["source_id"]


def _fingerprint_of(files):
    organization = SimpleNamespace(id=uuid.uuid4())
    return stored_upload_fingerprint(organization.id, _upload(organization, files))


def _version(agent, source_id, *, parent=None, trigger=Trigger.CONNECT, **changes):
    """As each caller makes one: the value read first, then passed in."""
    source = {"kind": "archive", "archive_artifact_id": source_id}
    return create_agent_version(
        agent,
        parent=parent,
        env=None,
        source=source,
        agent_payload={"connector": "auto", "config": {}},
        trigger=trigger,
        source_fingerprint=uploaded_fingerprint(agent.organization_id, source),
        **changes,
    )


def _runtime(version):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)


def _on(version):
    return _runtime(version).source_fingerprint


class TestTheUploadsFingerprint:
    def test_it_is_the_one_the_kit_computes(self):
        assert _fingerprint_of(KIT_FILES) == KIT_FINGERPRINT

    def test_a_name_nearly_one_it_leaves_out_counts_as_the_kit_counts_it(self):
        assert _fingerprint_of(NEAR_FILES) == NEAR_FINGERPRINT

    def test_the_order_the_files_arrive_in_does_not_count(self):
        files = dict(reversed(KIT_FILES.items()))
        assert _fingerprint_of(files) == KIT_FINGERPRINT

    @pytest.mark.parametrize(
        "changed",
        [
            {"agent.py": b"print('agent') "},
            {"agent2.py": b"print('agent')"},
            {**AGENT, "more.py": b""},
        ],
        ids=["content", "name", "another_file"],
    )
    def test_another_tree_has_another(self, changed):
        assert _fingerprint_of(changed) != _fingerprint_of(AGENT)

    @pytest.mark.parametrize(
        "ignored",
        [
            ".git/HEAD",
            ".mypy_cache/x",
            ".pytest_cache/x",
            ".ruff_cache/x",
            ".venv/bin/python",
            "pkg/__pycache__/x.pyc",
            "web/node_modules/x.js",
        ],
    )
    def test_what_the_kit_ignores_does_not_count(self, ignored):
        assert _fingerprint_of({**AGENT, ignored: b"x"}) == _fingerprint_of(AGENT)

    @pytest.mark.parametrize(
        "files",
        [
            {"a": b"1", "a/b": b"2"},
            {"a/b/c": b"1", "a/b": b"2", "a/b-c": b"3"},
            {"a": b"1", "a/b/c": b"2"},
            {"a": b"1", "a-b": b"2", "a/b": b"3", "a/c": b"4", "a0": b"5"},
            {".git": b"1", ".git/config": b"2"},
        ],
        ids=["parent", "nested", "grandparent", "among_others", "left_out"],
    )
    def test_a_path_that_is_a_file_and_a_folder_has_none(self, files):
        assert _fingerprint_of(files) is None

    @pytest.mark.parametrize(
        "files",
        [
            {"a": b"1", "ab": b"2", "a-b/c": b"3", "a.py": b"4"},
            {"a/b": b"1", "a/bc": b"2", "ab/c": b"3"},
            {"a/b": b"1", "a-b": b"2", "a\x01b": b"3", "A/b": b"4"},
        ],
    )
    def test_names_that_only_begin_alike_are_hashed_in_folder_order(self, files):
        digest = hashlib.sha256()
        for path in sorted(files, key=lambda one: one.split("/")):
            digest.update(len(path).to_bytes(8, "big") + path.encode() + files[path])
        assert _fingerprint_of(files) == digest.hexdigest()

    def test_a_very_deep_name_is_hashed_as_fast_as_it_is_long(self):
        started = time.process_time()
        assert _fingerprint_of({"a/" * 100_000 + "z": b"x"})
        assert time.process_time() - started < 5

    def test_one_path_twice_is_refused_before_anything_is_stored(self, uploads):
        organization = SimpleNamespace(id=uuid.uuid4())
        with pytest.raises(HostedHarnessError) as refused:
            store_source_archive(
                organization,
                [io.BytesIO(b"1"), io.BytesIO(b"2")],
                ["a/b.py", "a//b.py"],
                "folder",
            )
        assert refused.value.code == "source_path_duplicate"
        assert uploads.objects == {}

    @pytest.mark.parametrize("way", ["folder", "zip"])
    def test_the_client_that_uploads_is_not_given_it(self, user, way):
        client = APIClient()
        client.force_authenticate(user=user)
        files = {"agent.py": b"print(1)", "src/tools.py": b"x = 1\n"}
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as archive:
            for path, data in files.items():
                archive.writestr(path, data)
        sent: dict[str, Any] = {
            "folder": {
                "files": [io.BytesIO(data) for data in files.values()],
                "paths": list(files),
                "name": "a",
            },
            "zip": {"archive": SimpleUploadedFile("a.zip", packed.getvalue())},
        }
        answer = client.post(
            "/simulate/api/harness-jobs/sources/", sent[way], format="multipart"
        )
        assert answer.status_code == 201, answer.content
        told = {"source_id", "name", "file_count", "total_bytes"}
        assert set(answer.json()) == told
        kept = stored_upload_fingerprint(
            user.organization.id, answer.json()["source_id"]
        )
        assert kept is not None
        assert kept == _fingerprint_of(files)

    def test_a_name_that_is_not_text_has_none(self):
        assert _fingerprint_of({"bad\udc80.py": b"x"}) is None

    def test_the_archive_holds_the_same_files(self, uploads):
        organization = SimpleNamespace(id=uuid.uuid4())
        source_id = _upload(organization, KIT_FILES)

        body = uploads.objects[_source_object_key(organization.id, source_id)]
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            held = {}
            for one in tar:
                member = tar.extractfile(one)
                assert member is not None
                held[one.name] = member.read()
            modes = {one.name: one.mode for one in tar.getmembers()}
        assert held == {f"source/{path}": data for path, data in KIT_FILES.items()}
        assert modes["source/run.sh"] == 0o755
        assert modes["source/agent.py"] == 0o644

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "64ca",
            KIT_FINGERPRINT.upper(),
            f"sha256:{KIT_FINGERPRINT}",
            f"{KIT_FINGERPRINT}a",
            f"{KIT_FINGERPRINT}\n",
        ],
        ids=["empty", "short", "upper", "prefixed", "long", "newline"],
    )
    def test_a_stored_value_that_is_not_one_reads_as_none(self, uploads, value):
        organization = SimpleNamespace(id=uuid.uuid4())
        source_id = _upload(organization, AGENT)
        key = _source_object_key(organization.id, source_id)
        uploads.metadata[key]["source-fingerprint"] = value

        assert stored_upload_fingerprint(organization.id, source_id) is None

    def test_it_is_read_under_a_plain_key_too(self, uploads, monkeypatch):
        organization = SimpleNamespace(id=uuid.uuid4())
        source_id = _upload(organization, AGENT)
        kept = uploads.metadata[_source_object_key(organization.id, source_id)]
        monkeypatch.setattr(
            uploads, "stat_object", lambda *_args: SimpleNamespace(metadata=kept)
        )
        assert stored_upload_fingerprint(organization.id, source_id)

    @pytest.mark.parametrize(
        "name",
        ["\u4e2d" * 255, "\u4e2d" * 218, "\U0001f600" * 255, "x" * 300],
        ids=["255_wide", "218_wide", "255_wider", "300_plain"],
    )
    def test_a_long_folder_name_leaves_the_metadata_room(self, uploads, name):
        organization = SimpleNamespace(id=uuid.uuid4())
        source_id = store_source_archive(
            organization, [io.BytesIO(b"print('agent')")], ["agent.py"], name
        )["source_id"]
        kept = uploads.metadata[_source_object_key(organization.id, source_id)]

        assert set(kept) == {"folder-name", "source-fingerprint"}
        assert sum(len(key) + len(value) for key, value in kept.items()) <= 2048
        shown = stored_upload_name(organization.id, source_id)
        assert shown and name.startswith(shown)
        # A limit with a margin under 2048: the name is cut to it, never shorter.
        assert len(shown) >= min(255, 1900 // len(quote(name[0])))


class _Answers(urllib3.PoolManager):
    """A real minio client's transport that answers with this status, or fails."""

    def __init__(self, answer, body=b"", content_type="text/plain"):
        super().__init__()
        self.answer = answer
        self.body = body
        self.content_type = content_type

    def urlopen(self, *_: Any, **__: Any) -> urllib3.HTTPResponse:
        if isinstance(self.answer, Exception):
            raise self.answer
        return urllib3.HTTPResponse(
            body=io.BytesIO(self.body),
            status=self.answer,
            headers={"Content-Type": self.content_type},
            preload_content=True,
        )


def _storage_that_answers(monkeypatch, region, *answer):
    client = Minio(
        "storage.test",
        access_key="key",
        secret_key="value",
        region=region,
        http_client=_Answers(*answer),
    )
    monkeypatch.setattr(storage_client, "_client", client)


@pytest.mark.parametrize("region", ["us-east-1", None], ids=["region", "no_region"])
@pytest.mark.parametrize(
    "answer",
    [
        400,
        401,
        403,
        404,
        408,
        409,
        429,
        500,
        502,
        503,
        MaxRetryError(Mock(), "/", None),
        ReadTimeoutError(Mock(), "/", "timed out"),
    ],
    ids=lambda one: str(one) if isinstance(one, int) else type(one).__name__,
)
class TestStorageThatDoesNotAnswer:
    """Whatever storage says, the version is made, without a value it was not given."""

    @pytest.fixture(autouse=True)
    def answers(self, agent, uploads, monkeypatch, answer, region):
        self.first = _version(agent, _upload(agent.organization, AGENT))
        self.other = _upload(agent.organization, OTHER)
        _storage_that_answers(monkeypatch, region, answer)

    def test_the_version_is_made_without_one(self, agent, caplog):
        with capture_logs() as logs, caplog.at_level("WARNING"):
            second = _version(agent, self.other, parent=self.first)

        # Never the parent's: that is another upload's.
        assert _on(self.first) is not None
        assert _on(second) is None
        told = caplog.text + str(logs)
        assert "source_upload_metadata_unread" in told
        assert self.other in told

    def test_its_folder_has_no_name(self, agent):
        assert stored_upload_name(agent.organization_id, self.other) is None


@pytest.mark.parametrize(
    "answer",
    [
        (200, b"", "application/xml"),
        (200, b"<html><body><br></body></html>", "text/html"),
        (403, b"<Error><Code>AccessDen", "application/xml"),
    ],
    ids=["empty", "a_page", "cut_short"],
)
def test_an_answer_that_cannot_be_read_leaves_it_without_one(
    agent, monkeypatch, caplog, answer
):
    """Without a region the bucket's is asked for first, and that answer is read."""
    source_id = _upload(agent.organization, AGENT)
    _storage_that_answers(monkeypatch, None, *answer)
    with capture_logs() as logs, caplog.at_level("WARNING"):
        version = _version(agent, source_id)
    assert _on(version) is None
    assert "source_upload_metadata_unread" in caplog.text + str(logs)


class TestAVersionsFingerprint:
    def test_a_connected_upload_has_its_uploads(self, agent):
        version = _version(agent, _upload(agent.organization, KIT_FILES))
        assert _on(version) == KIT_FINGERPRINT

    def test_a_new_upload_has_its_own_and_the_older_version_keeps_its(self, agent):
        first = _version(agent, _upload(agent.organization, AGENT))

        second = upload_version(
            agent,
            archive_artifact_id=uuid.UUID(_upload(agent.organization, OTHER)),
        )

        assert second.id != first.id
        assert _on(second) == _fingerprint_of(OTHER)
        assert _on(first) == _fingerprint_of(AGENT)

    def test_the_same_files_again_are_the_older_version(self, agent):
        first = _version(agent, _upload(agent.organization, AGENT))

        again = upload_version(
            agent,
            archive_artifact_id=uuid.UUID(_upload(agent.organization, AGENT)),
        )

        assert again.id == first.id
        assert _on(again) == _fingerprint_of(AGENT)

    def test_a_change_of_anything_else_keeps_it(self, agent, uploads):
        first = _version(agent, _upload(agent.organization, AGENT))

        uploads.asked.clear()
        values = credentials_version(agent, secret_values={"API_KEY": "value"})
        prompt = create_agent_version(
            agent,
            parent=first,
            env=None,
            prompt="New prompt.",
            trigger=Trigger.PROMPT,
        )

        assert len({first.id, values.id, prompt.id}) == 3
        assert uploads.asked == []
        assert _on(values) == _on(prompt) == _fingerprint_of(AGENT)

    def test_a_github_source_has_none(self, agent, uploads):
        source = {
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "commit_sha": "c" * 40,
            # Accepted on any source, and of no meaning on this one.
            "archive_artifact_id": _upload(agent.organization, AGENT),
        }
        assert uploaded_fingerprint(agent.organization_id, source) is None
        assert uploads.asked == []

    def test_moving_an_upload_to_github_drops_it(self, agent):
        first = _version(agent, _upload(agent.organization, AGENT))

        moved = create_agent_version(
            agent,
            parent=first,
            env=None,
            source={
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "commit_sha": "c" * 40,
                # Accepted on any source, and of no meaning on this one.
                "archive_artifact_id": _upload(agent.organization, AGENT),
            },
            trigger=Trigger.PUSH,
        )

        assert _on(moved) is None

    def test_an_upload_stored_before_fingerprints_has_none(self, agent, uploads):
        source_id = _upload(agent.organization, AGENT)
        uploads.metadata[_source_object_key(agent.organization_id, source_id)] = {
            "folder-name": "folder"
        }
        assert _on(_version(agent, source_id)) is None

    def test_an_upload_that_is_gone_has_none(self, agent):
        assert _on(_version(agent, str(uuid.uuid4()))) is None

    def test_making_a_version_asks_storage_nothing(self, agent, uploads):
        """It holds the agent's lock, and its callers hold more."""
        source_id = _upload(agent.organization, AGENT)
        create_agent_version(
            agent,
            parent=None,
            env=None,
            source={"kind": "archive", "archive_artifact_id": source_id},
            agent_payload={"connector": "auto", "config": {}},
            trigger=Trigger.CONNECT,
        )
        assert uploads.asked == []

    def test_it_is_not_part_of_the_versions_identity(self, agent, uploads):
        source_id = _upload(agent.organization, AGENT)
        version = _version(agent, source_id)
        uploads.metadata.clear()
        for key in uploads.objects:
            uploads.metadata[key] = {}

        again = _version(agent, source_id, parent=version)

        assert again.id == version.id
        assert _on(version) == _fingerprint_of(AGENT)

    def test_another_organizations_upload_is_not_read(self, agent):
        other = SimpleNamespace(id=uuid.uuid4())
        assert _on(_version(agent, _upload(other, AGENT))) is None


class TestAnEnvironmentsFingerprint:
    """The version filled in for an environment that has none: filled without asking
    storage, under the environment's lock, and given its fingerprint afterwards.
    Environments share it, each on a source of its own."""

    @pytest.fixture(autouse=True)
    def versioning_on(self, settings):
        settings.HARNESS_VERSIONING_ENABLED = True

    @pytest.fixture
    def shared(self, user, workspace):
        definition = _definition(user, workspace)
        _agent_version(definition)
        return definition

    def _built(self, user, workspace, uploads, key, definition, source):
        environment = _legacy(user, workspace, key, uploads, definition=definition)
        agent = {**environment.payload["agent"], "secret_refs": {}}
        environment.payload = {**environment.payload, "agent": agent, "source": source}
        environment.save(update_fields=["payload", "updated_at"])
        uploads.asked.clear()
        assert fill_agent_pin(environment) is True
        assert uploads.asked == []
        environment.save(update_fields=["agent_version", "updated_at"])
        return HostedHarnessJob.no_workspace_objects.get(id=environment.id)

    def _from_upload(self, user, workspace, uploads, key, definition, files):
        source_id = _upload(user.organization, files)
        return self._built(
            user,
            workspace,
            uploads,
            key,
            definition,
            {"kind": "archive", "archive_artifact_id": source_id},
        )

    def _give(self, environment, files):
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).update(source_fingerprint=_fingerprint_of(files))

    def test_its_own_environment_reads_it(self, user, workspace, uploads, shared):
        environment = self._from_upload(
            user, workspace, uploads, "fp-filled", shared, AGENT
        )
        runtime = _runtime(environment.agent_version)
        assert runtime.source_fingerprint is None
        bare = effective_runtime(environment, runtime).hash
        self._give(environment, AGENT)
        runtime = _runtime(environment.agent_version)

        facts = effective_runtime(environment, runtime)

        assert facts.source_fingerprint == _fingerprint_of(AGENT)
        # Not part of a legacy row's identity either.
        assert facts.hash == bare

    @pytest.mark.parametrize("files", [OTHER, None], ids=["upload", "github"])
    def test_an_environment_on_another_source_does_not_take_it(
        self, user, workspace, uploads, shared, files
    ):
        first = self._from_upload(
            user, workspace, uploads, "fp-shared-1", shared, AGENT
        )
        self._give(first, AGENT)
        second = (
            self._from_upload(user, workspace, uploads, "fp-shared-2", shared, files)
            if files
            else self._built(
                user,
                workspace,
                uploads,
                "fp-shared-2",
                shared,
                {"kind": "github", "repository": "acme/agent", "ref": "main"},
            )
        )
        assert second.agent_version_id == first.agent_version_id
        runtime = _runtime(second.agent_version)

        assert effective_runtime(second, runtime).source_fingerprint is None
        assert runtime.source_fingerprint == _fingerprint_of(AGENT)
        runtime.refresh_from_db()
        assert runtime.source_fingerprint == _fingerprint_of(AGENT)

    @pytest.mark.parametrize("same", [True, False], ids=["same_upload", "another"])
    def test_a_values_change_takes_only_its_environments_own(
        self, user, workspace, uploads, shared, same
    ):
        first = self._from_upload(
            user, workspace, uploads, "fp-values-1", shared, AGENT
        )
        self._give(first, AGENT)
        environment = (
            first
            if same
            else self._from_upload(
                user, workspace, uploads, "fp-values-2", shared, OTHER
            )
        )

        changed = create_agent_version(
            shared,
            parent=environment.agent_version,
            env=environment,
            secret_values={"OPENAI_API_KEY": "value"},
            trigger=Trigger.CREDENTIALS,
            activate=False,
        )

        assert _runtime(changed).source == {
            "archive_artifact_id": environment.payload["source"]["archive_artifact_id"]
        }
        assert _on(changed) == (_fingerprint_of(AGENT) if same else None)


class TestWhoReadsIt:
    """Each way an upload becomes a version reads the value before its transaction."""

    @pytest.fixture(autouse=True)
    def on(self, settings):
        settings.HARNESS_AGENT_READING_ENABLED = True
        settings.HARNESS_VERSIONING_ENABLED = True
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True

    @pytest.fixture
    def hosted(self, settings):
        settings.HARNESS_PROVIDER = "hosted"

    def _source(self, organization, files=AGENT):
        return {
            "kind": "archive",
            "archive_artifact_id": _upload(organization, files),
        }

    def test_connecting_an_upload(self, user, workspace, uploads):
        source = self._source(user.organization)
        made = connect_agent(
            organization=user.organization,
            workspace=workspace,
            user=user,
            source=source,
            name="support",
        )
        assert _on(made.version) == _fingerprint_of(AGENT)
        assert set(uploads.asked) == {0}

    def test_a_new_upload_of_an_agent(self, agent, uploads):
        _version(agent, _upload(agent.organization, AGENT))
        uploads.asked.clear()
        second = upload_version(
            agent, archive_artifact_id=uuid.UUID(_upload(agent.organization, OTHER))
        )
        assert _on(second) == _fingerprint_of(OTHER)
        assert set(uploads.asked) == {0}

    def test_a_new_upload_of_an_environments_agent(self, user, workspace, uploads):
        environment = _environment(user, workspace, "fp-edit", uploads, edit=_archive)
        source = self._source(user.organization, OTHER)
        uploads.asked.clear()

        version = change_agent_source(
            environment,
            user=user,
            archive_artifact_id=uuid.UUID(source["archive_artifact_id"]),
            make_default=False,
        )

        assert _on(version) == _fingerprint_of(OTHER)
        assert set(uploads.asked) == {0}

    def _create(self, user, workspace, source, *, key=None, metadata=None):
        client = APIClient()
        client.force_authenticate(user=user)
        body = _body(source=source, values=VALUES, metadata=metadata)
        return _job(_post(client, workspace, body, key))

    @pytest.mark.usefixtures("hosted", "gates")
    def test_creating_an_environment(self, user, workspace, uploads):
        source = self._source(user.organization)

        job = self._create(user, workspace, source, key="fp-create")

        assert uploads.asked == [0]
        assert _on(job.agent_version) == _fingerprint_of(AGENT)

        # Sent again, it answers with the same environment and asks nothing.
        uploads.asked.clear()
        assert self._create(user, workspace, source, key="fp-create").id == job.id
        assert uploads.asked == []

    @pytest.mark.usefixtures("hosted", "gates")
    def test_creating_one_for_a_connected_agent_asks_nothing(
        self, agent, user, workspace, uploads
    ):
        version = _version(agent, _upload(agent.organization, AGENT))
        # Ready to build from: its check passed and a person looked at what it found.
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            found_checked_at=timezone.now()
        )
        uploads.asked.clear()

        job = self._create(
            user,
            workspace,
            self._source(user.organization, OTHER),
            metadata={"agent_definition_id": str(agent.id)},
        )

        assert job.agent_version_id == version.id
        assert uploads.asked == []

    def test_an_environments_first_version_takes_the_one_given(self, monkeypatch):
        """The value the creation read reaches the version."""
        made = []

        def create(*_args, **kwargs):
            made.append(kwargs["source_fingerprint"])
            raise LookupError

        monkeypatch.setattr(harness_agent_versions, "create_agent_version", create)
        monkeypatch.setattr(harness_agent_versions, "_shared_key", lambda *_args: "key")
        monkeypatch.setattr(
            harness_agent_versions,
            "_shared_definition",
            lambda *_args, **_kwargs: SimpleNamespace(id=uuid.uuid4()),
        )
        monkeypatch.setattr(
            harness_agent_versions, "environment_owned", lambda *_args: True
        )
        with pytest.raises(LookupError):
            harness_agent_versions.ensure_environment_agent(
                Mock(payload={"agent": {}, "source": {}, "metadata": {}}),
                submitted=Mock(secret_set=Mock(env={}, files={}), provider_secrets={}),
                check=Mock(),
                source_fingerprint=KIT_FINGERPRINT,
            )
        assert made == [KIT_FINGERPRINT]

    def test_a_fixs_candidate(self, agent, uploads):
        base = _version(agent, _upload(agent.organization, AGENT))
        run: Any = SimpleNamespace(
            id=uuid.uuid4(),
            organization=agent.organization,
            organization_id=agent.organization_id,
            base_agent_version=base,
            environment=None,
        )
        kind = VersionedSourceAgent()
        uploads.asked.clear()

        prepared = kind.prepare_candidate(run, OTHER, 1)
        with transaction.atomic():
            version = kind.candidate_version(run, prepared, 1)

        # It has just stored the upload: the value is in memory.
        assert uploads.asked == []
        assert _on(version) == _fingerprint_of(OTHER)


def _zip_upload(organization, files, filename):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    upload = SimpleUploadedFile(filename, packed.getvalue())
    with unpack_source_zip(upload, 4096, 10) as (found, paths, name):
        return store_source_archive(organization, found, paths, name)["source_id"]


def _connected_with_entry(agent, files, entry):
    return create_agent_version(
        agent,
        parent=None,
        env=None,
        source={
            "kind": "archive",
            "archive_artifact_id": _upload(agent.organization, files),
        },
        agent_payload={"connector": "auto", "config": {}, "entry": entry},
        trigger=Trigger.CONNECT,
    )


class TestANewUploadsEntry:
    def test_an_entry_under_a_kept_wrapper_follows_the_stripped_upload(self, agent):
        first = _connected_with_entry(
            agent,
            {"my-agent/agent.py": b"print(1)", "my-agent/tools.py": b"x = 1"},
            "my-agent/agent.py",
        )
        archive = _zip_upload(
            agent.organization,
            {"my-agent/agent.py": b"print(2)", "my-agent/tools.py": b"x = 1"},
            "my-agent-v2.zip",
        )

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        assert _runtime(second).agent_payload["entry"] == "agent.py"
        assert _runtime(first).agent_payload["entry"] == "my-agent/agent.py"

    def test_an_entry_the_upload_does_not_hold_is_cleared_to_be_detected_again(
        self, agent
    ):
        first = _connected_with_entry(
            agent, {"bots/support.py": b"print(1)"}, "bots/support.py"
        )
        archive = _upload(agent.organization, {"main.py": b"print(2)"})

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        runtime = _runtime(second)
        assert "entry" not in runtime.agent_payload
        assert "metadata" not in harness_agent_versions._preflight_payload(
            runtime, harness_agent_versions.CredentialSet(), {}
        )
        assert _runtime(first).agent_payload["entry"] == "bots/support.py"

    def test_an_entry_the_upload_still_holds_is_kept(self, agent):
        _connected_with_entry(
            agent,
            {"my-agent/agent.py": b"print(1)", "agent.py": b"print(0)"},
            "my-agent/agent.py",
        )
        archive = _upload(
            agent.organization,
            {"my-agent/agent.py": b"print(2)", "agent.py": b"print(0)"},
        )

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        assert _runtime(second).agent_payload["entry"] == "my-agent/agent.py"


class TestANewUploadsFolder:
    @pytest.mark.parametrize(
        ("connected", "uploaded"),
        [
            (
                {"support_agent/__init__.py": b"", "support_agent/agent.py": b"1"},
                {"support_agent/__init__.py": b"", "support_agent/agent.py": b"2"},
            ),
            ({"src/agent.py": b"print(1)"}, {"src/agent.py": b"print(2)"}),
        ],
        ids=["package-layout", "only-src"],
    )
    def test_an_agent_connected_at_the_archive_root_stays_there(
        self, agent, connected, uploaded
    ):
        _version(agent, _upload(agent.organization, connected))
        archive = _upload(agent.organization, uploaded)

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        assert _runtime(second).source == {"archive_artifact_id": archive}

    def test_a_repository_folder_is_not_carried_onto_an_upload(self, agent):
        create_agent_version(
            agent,
            parent=None,
            env=None,
            source={
                "kind": "github",
                "repository": "acme/agents",
                "ref": "main",
                "commit_sha": "c" * 40,
                "subfolder": "support",
            },
            agent_payload={"connector": "auto", "config": {}},
            trigger=Trigger.CONNECT,
        )
        archive = _upload(agent.organization, {"support/agent.py": b"print(2)"})

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        assert _runtime(second).source == {"archive_artifact_id": archive}


def _zip_upload(organization, files, filename):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    upload = SimpleUploadedFile(filename, packed.getvalue())
    with unpack_source_zip(upload, 4096, 10) as (found, paths, name):
        return store_source_archive(organization, found, paths, name)["source_id"]


def _connected_with_entry(agent, files, entry):
    return create_agent_version(
        agent,
        parent=None,
        env=None,
        source={
            "kind": "archive",
            "archive_artifact_id": _upload(agent.organization, files),
        },
        agent_payload={"connector": "auto", "config": {}, "entry": entry},
        trigger=Trigger.CONNECT,
    )


class TestANewUploadsEntry:
    def test_an_entry_under_a_kept_wrapper_follows_the_stripped_upload(self, agent):
        first = _connected_with_entry(
            agent,
            {"my-agent/agent.py": b"print(1)", "my-agent/tools.py": b"x = 1"},
            "my-agent/agent.py",
        )
        archive = _zip_upload(
            agent.organization,
            {"my-agent/agent.py": b"print(2)", "my-agent/tools.py": b"x = 1"},
            "my-agent-v2.zip",
        )

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        assert _runtime(second).agent_payload["entry"] == "agent.py"
        assert _runtime(first).agent_payload["entry"] == "my-agent/agent.py"

    def test_an_entry_the_upload_does_not_hold_is_cleared_to_be_detected_again(
        self, agent
    ):
        first = _connected_with_entry(
            agent, {"bots/support.py": b"print(1)"}, "bots/support.py"
        )
        archive = _upload(agent.organization, {"main.py": b"print(2)"})

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        runtime = _runtime(second)
        assert "entry" not in runtime.agent_payload
        assert "metadata" not in harness_agent_versions._preflight_payload(
            runtime, harness_agent_versions.CredentialSet(), {}
        )
        assert _runtime(first).agent_payload["entry"] == "bots/support.py"

    def test_an_entry_the_upload_still_holds_is_kept(self, agent):
        _connected_with_entry(
            agent,
            {"my-agent/agent.py": b"print(1)", "agent.py": b"print(0)"},
            "my-agent/agent.py",
        )
        archive = _upload(
            agent.organization,
            {"my-agent/agent.py": b"print(2)", "agent.py": b"print(0)"},
        )

        second = upload_version(agent, archive_artifact_id=uuid.UUID(archive))

        assert _runtime(second).agent_payload["entry"] == "my-agent/agent.py"
