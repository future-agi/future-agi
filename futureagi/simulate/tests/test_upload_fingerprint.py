"""The fingerprint of an upload: the kit's, kept with the upload and on its versions."""

import hashlib
import io
import tarfile
import time
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from minio.error import S3Error

from simulate.models import (
    AgentDefinition,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.agent_versions import (
    credentials_version,
    upload_version,
)
from simulate.services.harness_agent_versions import (
    create_agent_version,
    fill_agent_pin,
)
from simulate.services.harness_versioning.backfill import effective_runtime
from simulate.services.hosted_harness_gateway import (
    _source_object_key,
    store_source_archive,
    stored_upload_fingerprint,
)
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
    return create_agent_version(
        agent,
        parent=parent,
        env=None,
        source={"kind": "archive", "archive_artifact_id": source_id},
        agent_payload={"connector": "auto", "config": {}},
        trigger=trigger,
        **changes,
    )


def _runtime(version):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)


def _on(version):
    return _runtime(version).source_fingerprint


class TestTheUploadsFingerprint:
    def test_it_is_the_one_the_kit_computes(self):
        assert _fingerprint_of(KIT_FILES) == KIT_FINGERPRINT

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
        "value", ["", "64ca", KIT_FINGERPRINT.upper(), f"sha256:{KIT_FINGERPRINT}"]
    )
    def test_a_stored_value_that_is_not_one_reads_as_none(self, uploads, value):
        organization = SimpleNamespace(id=uuid.uuid4())
        source_id = _upload(organization, AGENT)
        key = _source_object_key(organization.id, source_id)
        uploads.metadata[key]["source-fingerprint"] = value

        assert stored_upload_fingerprint(organization.id, source_id) is None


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

    def test_a_change_of_anything_else_keeps_it(self, agent):
        first = _version(agent, _upload(agent.organization, AGENT))

        values = credentials_version(agent, secret_values={"API_KEY": "value"})
        prompt = create_agent_version(
            agent,
            parent=first,
            env=None,
            prompt="New prompt.",
            trigger=Trigger.PROMPT,
        )

        assert len({first.id, values.id, prompt.id}) == 3

        assert _on(values) == _on(prompt) == _fingerprint_of(AGENT)

    def test_a_github_version_has_none(self, agent):
        version = create_agent_version(
            agent,
            parent=None,
            env=None,
            source={
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "commit_sha": "c" * 40,
                # Accepted on any source, and of no meaning on this one.
                "archive_artifact_id": _upload(agent.organization, AGENT),
            },
            agent_payload={"connector": "auto", "config": {}},
            trigger=Trigger.CONNECT,
        )
        assert _on(version) is None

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

    def test_storage_out_of_reach_makes_the_version_without_one(self, agent, uploads):
        source_id = _upload(agent.organization, AGENT)
        uploads.down = S3Error(
            Mock(), "SlowDown", "busy", "key", "request", "host", "bucket"
        )
        assert _on(_version(agent, source_id)) is None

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
    """The version a build fills in for an environment that has none. Environments
    share it, each on a source of its own."""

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
        assert fill_agent_pin(environment) is True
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

    def test_the_filled_version_has_its_uploads(self, user, workspace, uploads, shared):
        environment = self._from_upload(
            user, workspace, uploads, "fp-filled", shared, AGENT
        )
        runtime = _runtime(environment.agent_version)
        assert runtime.source_fingerprint == _fingerprint_of(AGENT)
        facts = effective_runtime(environment, runtime)
        assert facts.source_fingerprint == _fingerprint_of(AGENT)

    @pytest.mark.parametrize("files", [OTHER, None], ids=["upload", "github"])
    def test_an_environment_on_another_source_does_not_take_it(
        self, user, workspace, uploads, shared, files
    ):
        first = self._from_upload(
            user, workspace, uploads, "fp-shared-1", shared, AGENT
        )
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
        runtime.refresh_from_db()
        assert runtime.source_fingerprint == _fingerprint_of(AGENT)

    @pytest.mark.parametrize("same", [True, False], ids=["same_upload", "another"])
    def test_a_values_change_takes_only_its_environments_own(
        self, user, workspace, uploads, shared, same
    ):
        first = self._from_upload(
            user, workspace, uploads, "fp-values-1", shared, AGENT
        )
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
