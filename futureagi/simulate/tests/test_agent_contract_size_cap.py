"""Agent contracts enforce the 5 MiB size limit across archive extraction,
contract storage, bounded storage reads, and the agent-version values API."""

import io
import tarfile
import uuid
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services.agent_contracts import (
    CONTRACT_MAX_BYTES,
    contract_bytes,
    store_build_contract,
    store_environment_contract,
    store_version_contract,
    stored_version_contract,
)
from simulate.services.hosted_harness_gateway import authored_contract
from simulate.tests.test_code_archives import (
    storage as storage,  # noqa: F401 - pytest fixture
)
from tfc.tests.sign_in import password_sign_in

pytestmark = pytest.mark.django_db

ONE_MIB = 1_048_576
LOCAL_AUTH = {
    "runtime": {
        "interface": {
            "local_auth": {
                "server_environment": "AGENT_API_TOKEN",
                "template_variable": "agent_api_token",
            }
        }
    }
}


def _archive_with_contract(raw_json: bytes, *, member_name: str = "contract.json"):
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as tar:
        info = tarfile.TarInfo(member_name)
        info.size = len(raw_json)
        tar.addfile(info, io.BytesIO(raw_json))
    return body.getvalue()


def _sized_contract(target_bytes: int, extra: dict | None = None) -> dict:
    base = dict(extra or {})
    base["system_prompt_excerpt"] = ""
    overhead = len(contract_bytes(base))
    pad_len = target_bytes - overhead
    assert pad_len >= 0
    contract = {**base, "system_prompt_excerpt": "a" * pad_len}
    assert len(contract_bytes(contract)) == target_bytes
    return contract


def _job(organization):
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=organization.id,
        payload={"source": {"kind": "github"}, "metadata": {}},
        agent_version=None,
        agent_version_id=None,
        environment_id=None,
        environment_version_id=None,
    )


class _CountingStream:
    """In-memory response stream that records each read size and bytes read."""

    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)
        self.asked: list[int | None] = []
        self.bytes_read = 0
        self.closed = False
        self.released = False

    def read(self, amount: int | None = None) -> bytes:
        self.asked.append(amount)
        chunk = self._buf.read() if amount is None else self._buf.read(amount)
        self.bytes_read += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


@pytest.fixture
def objects(storage):  # noqa: F811
    return storage


@pytest.fixture
def definition(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="contract-cap-agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def version(definition):
    return definition.create_version(
        description="v1", commit_message="v1", status="active"
    )


@pytest.fixture
def setup_row(version):
    return AgentVersionSetup.no_workspace_objects.create(
        agent_version=version,
        status=AgentVersionSetup.Status.STORED,
        contract_object_key="",
    )


class TestBuildContractSizeCap:
    def test_oversized_build_contract_is_rejected_and_never_uploaded(
        self, objects, organization, version, setup_row, monkeypatch
    ):
        oversized = _sized_contract(CONTRACT_MAX_BYTES + 1)
        archive = _archive_with_contract(contract_bytes(oversized))
        put_calls = []
        real_put = objects.put_object

        def spy_put(*args, **kwargs):
            put_calls.append((args, kwargs))
            return real_put(*args, **kwargs)

        monkeypatch.setattr(objects, "put_object", spy_put)

        stored = store_build_contract(
            _job(organization), agent_version_id=version.id, archive=archive
        )

        setup_row.refresh_from_db()
        assert stored is False
        assert setup_row.contract_object_key == ""
        assert put_calls == []
        assert objects.objects == {}

    def test_one_mib_build_contract_is_stored_and_readable(
        self, objects, organization, version, setup_row
    ):
        valid = _sized_contract(ONE_MIB, extra={"agent": {"name": "support"}})
        archive = _archive_with_contract(contract_bytes(valid))

        stored = store_build_contract(
            _job(organization), agent_version_id=version.id, archive=archive
        )

        setup_row.refresh_from_db()
        assert stored is True
        assert setup_row.contract_object_key != ""
        assert setup_row.contract_object_key in objects.objects
        assert stored_version_contract(version.id) == valid

    @pytest.mark.parametrize("member_name", ["contract.json", "./contract.json"])
    def test_authored_contract_rejects_oversized_member_and_accepts_exact_cap(
        self, member_name
    ):
        oversized_raw = contract_bytes(_sized_contract(CONTRACT_MAX_BYTES + 1))
        exact_contract = _sized_contract(
            CONTRACT_MAX_BYTES, extra={"modality": "voice"}
        )
        exact_raw = contract_bytes(exact_contract)

        oversized_archive = _archive_with_contract(
            oversized_raw, member_name=member_name
        )
        exact_archive = _archive_with_contract(exact_raw, member_name=member_name)

        assert authored_contract(oversized_archive) == {}
        assert authored_contract(exact_archive) == exact_contract

    def test_direct_store_version_and_environment_contract_enforce_cap(
        self, objects, organization, version, setup_row, monkeypatch
    ):
        oversized = _sized_contract(CONTRACT_MAX_BYTES + 1)
        exact = _sized_contract(CONTRACT_MAX_BYTES, extra={"agent": {"name": "cap"}})
        put_calls = []
        real_put = objects.put_object

        def spy_put(*args, **kwargs):
            put_calls.append((args, kwargs))
            return real_put(*args, **kwargs)

        monkeypatch.setattr(objects, "put_object", spy_put)

        with capture_logs() as logs:
            version_stored = store_version_contract(
                organization_id=organization.id,
                agent_version_id=version.id,
                contract=oversized,
            )
            env_key = store_environment_contract(
                organization_id=organization.id,
                environment_id=uuid.uuid4(),
                contract=oversized,
            )

        setup_row.refresh_from_db()
        assert version_stored is False
        assert env_key is None
        assert setup_row.contract_object_key == ""
        assert put_calls == []
        events = {entry["event"] for entry in logs}
        assert "agent_contract_too_large" in events
        assert "environment_contract_too_large" in events

        # Exact 5 MiB boundary succeeds.
        stored_exact = store_version_contract(
            organization_id=organization.id,
            agent_version_id=version.id,
            contract=exact,
        )
        assert stored_exact is True
        assert len(put_calls) == 1
        assert stored_version_contract(version.id) == exact


class TestBoundedContractReadAndValuesAPI:
    def test_stored_version_contract_returns_none_without_reading_past_cap(
        self, objects, version, setup_row, monkeypatch
    ):
        key = f"agent-contracts/org/def/{version.id}/oversized.json"
        setup_row.contract_object_key = key
        setup_row.save(update_fields=["contract_object_key"])
        oversized_body = contract_bytes(_sized_contract(CONTRACT_MAX_BYTES + ONE_MIB))
        stream = _CountingStream(oversized_body)
        monkeypatch.setattr(objects, "get_object", lambda _bucket, _key: stream)

        with capture_logs() as logs:
            result = stored_version_contract(version.id)

        assert result is None
        assert stream.asked == [CONTRACT_MAX_BYTES + 1]
        assert stream.bytes_read == CONTRACT_MAX_BYTES + 1
        assert stream.closed is True
        assert stream.released is True
        assert any(e["event"] == "agent_contract_too_large" for e in logs)

    def test_version_values_http_reads_valid_contract_and_bounds_oversized_object(
        self,
        objects,
        settings,
        user,
        organization,
        workspace,
        definition,
        version,
        setup_row,
        monkeypatch,
    ):
        settings.HARNESS_VERSIONING_ENABLED = True
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=definition,
            organization=organization,
            workspace=workspace,
            hash=f"sha256:{'b' * 64}",
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            credential_names=["OPENAI_API_KEY"],
        )
        client = password_sign_in(user, workspace)
        url = (
            f"/simulate/agent-definitions/{definition.id}"
            f"/versions/{version.id}/values/"
        )

        # A 1 MiB contract stored through the build path surfaces local_auth names.
        valid = _sized_contract(ONE_MIB, extra=LOCAL_AUTH)
        archive = _archive_with_contract(contract_bytes(valid))
        stored = store_build_contract(
            _job(organization), agent_version_id=version.id, archive=archive
        )
        assert stored is True
        ok_resp = client.get(url)
        assert ok_resp.status_code == 200, ok_resp.content
        assert ok_resp.json()["made_by_environment"] == [
            "AGENT_API_TOKEN",
            "agent_api_token",
        ]

        # If storage holds an oversized object under the contract key, the API
        # never reads past cap + 1 and treats the oversized contract as absent.
        oversized_body = contract_bytes(
            _sized_contract(CONTRACT_MAX_BYTES + ONE_MIB, extra=LOCAL_AUTH)
        )
        stream = _CountingStream(oversized_body)
        monkeypatch.setattr(objects, "get_object", lambda _bucket, _key: stream)

        capped_resp = client.get(url)
        assert capped_resp.status_code == 200, capped_resp.content
        assert capped_resp.json()["made_by_environment"] == []
        assert stream.asked == [CONTRACT_MAX_BYTES + 1]
        assert stream.bytes_read == CONTRACT_MAX_BYTES + 1
        assert stream.closed is True
        assert stream.released is True
