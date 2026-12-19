"""Unit tests for resetting one agent's unreadable endpoint credential sets."""

from __future__ import annotations

import io
import json
import logging
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command

from simulate.services.harness_versioning import hashing
from simulate.services.reset_unreadable_credentials import (
    UnreadableCredentialsResetError,
    reset_unreadable_agent_credentials,
)


class _FakeQuerySet:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter(self, **kwargs):
        out = self._rows
        for k, v in kwargs.items():
            if k == "deleted":
                out = [r for r in out if getattr(r, "deleted", False) == v]
            elif k == "agent_definition_id":
                out = [r for r in out if str(r.agent_definition_id) == str(v)]
            elif k == "id":
                out = [r for r in out if str(r.id) == str(v)]
            elif k == "hash":
                out = [r for r in out if r.hash == v]
        return _FakeQuerySet(out)

    def exclude(self, **kwargs):
        out = self._rows
        for k, v in kwargs.items():
            if k == "agent_definition_id":
                out = [r for r in out if str(r.agent_definition_id) != str(v)]
            elif k == "id":
                out = [r for r in out if str(r.id) != str(v)]
            elif k == "credential_blob__isnull":
                out = [r for r in out if (r.credential_blob is None) != v]
            elif k == "credential_blob":
                out = [r for r in out if r.credential_blob != v]
            elif k == "preflight_status__in":
                out = [r for r in out if r.preflight_status not in v]
        return _FakeQuerySet(out)

    def select_for_update(self):
        return self

    def order_by(self, *fields):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def get(self, **kwargs):
        res = self.filter(**kwargs).first()
        if res is None:
            raise LookupError("not found")
        return res

    def __iter__(self):
        return iter(self._rows)


class _FakeRuntime:
    def __init__(
        self,
        *,
        runtime_id,
        agent_definition_id,
        agent_version_id,
        credential_blob,
        credential_fingerprints=None,
        credential_names=None,
        hash_value="sha256:orig",
        preflight_status="ready",
        deleted=False,
    ):
        self.id = runtime_id
        self.agent_definition_id = agent_definition_id
        self.agent_version_id = agent_version_id
        self.credential_blob = credential_blob
        self.credential_fingerprints = dict(credential_fingerprints or {})
        self.credential_names = list(credential_names or [])
        self.credential_set_hash = "sha256:before"
        self.credential_names_hash = "sha256:names-before"
        self.hash = hash_value
        self.preflight_status = preflight_status
        self.deleted = deleted
        self.saved_update_fields = []

    def save(self, update_fields=None, **_kwargs):
        self.saved_update_fields.append(list(update_fields or []))


def _patch_models(monkeypatch, *, agents, runtimes, unreadable_ids):
    import simulate.services.reset_unreadable_credentials as mod

    agent_mgr = MagicMock()
    agent_mgr.filter.side_effect = lambda **kw: _FakeQuerySet(agents).filter(**kw)
    agent_mgr.select_for_update.return_value = agent_mgr
    agent_mgr.get.side_effect = lambda **kw: _FakeQuerySet(agents).get(**kw)

    rt_mgr = MagicMock()
    rt_mgr.filter.side_effect = lambda **kw: _FakeQuerySet(runtimes).filter(**kw)

    monkeypatch.setattr(
        mod, "AgentDefinition", SimpleNamespace(no_workspace_objects=agent_mgr)
    )
    monkeypatch.setattr(
        mod, "HarnessAgentVersionRuntime", SimpleNamespace(no_workspace_objects=rt_mgr)
    )
    monkeypatch.setattr(mod.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(
        mod,
        "credential_set_readable",
        lambda rt: str(rt.id) not in {str(x) for x in unreadable_ids},
    )
    monkeypatch.setattr(
        mod,
        "_runtime_hash",
        lambda rt, after=None: (
            f"sha256:chained:{after}" if after else "sha256:colliding"
        ),
    )


@pytest.mark.unit
def test_dry_run_leaves_runtimes_unchanged_and_reports_ids_only(monkeypatch, caplog):
    agent_id = uuid.uuid4()
    rt_bad = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::SECRET_SHOULD_NEVER_PRINT",
        credential_names=["OPENAI_API_KEY"],
        credential_fingerprints={"OPENAI_API_KEY": "fp1"},
    )
    rt_good = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::READABLE_SECRET",
        credential_names=["ANTHROPIC_API_KEY"],
    )
    agent = SimpleNamespace(id=agent_id, provider="livekit")
    _patch_models(
        monkeypatch,
        agents=[agent],
        runtimes=[rt_bad, rt_good],
        unreadable_ids=[rt_bad.id],
    )

    with caplog.at_level(logging.INFO):
        result = reset_unreadable_agent_credentials(agent_id)

    assert result["dry_run"] is True
    assert result["applied"] is False
    assert result["unreadable_runtime_ids"] == [str(rt_bad.id)]
    assert result["cleared_runtime_ids"] == []
    assert result["skipped_readable_count"] == 1
    assert rt_bad.credential_blob == "enc::SECRET_SHOULD_NEVER_PRINT"
    assert rt_bad.saved_update_fields == []
    assert "SECRET_SHOULD_NEVER_PRINT" not in caplog.text


@pytest.mark.unit
def test_apply_clears_only_unreadable_sets_preserves_provider_aliases_and_rotates_hash(
    monkeypatch,
):
    agent_id = uuid.uuid4()
    rt_bad = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::BAD_SECRET",
        credential_names=["OPENAI_API_KEY", "VAPI_API_KEY"],
        credential_fingerprints={
            "OPENAI_API_KEY": "fp-openai",
            "VAPI_API_KEY": "fp-vapi-in-names",
            "LIVEKIT_API_KEY": "fp-livekit-alias-only",
        },
        hash_value="sha256:orig-bad",
    )
    rt_good = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::GOOD_SECRET",
        credential_names=["OPENAI_API_KEY"],
        hash_value="sha256:colliding",
    )
    other_agent_rt = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=uuid.uuid4(),
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::OTHER_GOOD",
        credential_names=["OPENAI_API_KEY"],
    )
    agent = SimpleNamespace(id=agent_id, provider="livekit")
    _patch_models(
        monkeypatch,
        agents=[agent],
        runtimes=[rt_bad, rt_good, other_agent_rt],
        unreadable_ids=[rt_bad.id],
    )

    result = reset_unreadable_agent_credentials(agent_id, apply=True)

    assert result["dry_run"] is False
    assert result["applied"] is True
    assert result["cleared_runtime_ids"] == [str(rt_bad.id)]
    assert rt_bad.credential_blob is None
    assert rt_bad.credential_names == []
    assert rt_bad.credential_fingerprints == {
        "LIVEKIT_API_KEY": "fp-livekit-alias-only"
    }
    assert rt_bad.credential_set_hash == hashing.credential_set_hash(
        {"LIVEKIT_API_KEY": "fp-livekit-alias-only"}
    )
    assert rt_bad.credential_names_hash == hashing.credential_names_hash([])
    assert rt_bad.hash == f"sha256:chained:{rt_good.agent_version_id}"
    assert rt_good.credential_blob == "enc::GOOD_SECRET"
    assert rt_good.saved_update_fields == []
    assert other_agent_rt.saved_update_fields == []


@pytest.mark.unit
def test_multi_agent_unreadable_blocks_apply_unless_allow_multi_agent(monkeypatch):
    agent_id = uuid.uuid4()
    other_agent_id = uuid.uuid4()
    rt_bad = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::BAD",
    )
    other_bad = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=other_agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::OTHER_BAD",
    )
    agent = SimpleNamespace(id=agent_id, provider="retell")
    _patch_models(
        monkeypatch,
        agents=[agent],
        runtimes=[rt_bad, other_bad],
        unreadable_ids=[rt_bad.id, other_bad.id],
    )

    with pytest.raises(UnreadableCredentialsResetError, match="other agents"):
        reset_unreadable_agent_credentials(agent_id, apply=True)
    assert rt_bad.saved_update_fields == []

    res = reset_unreadable_agent_credentials(
        agent_id, apply=True, allow_multi_agent=True
    )
    assert res["cleared_runtime_ids"] == [str(rt_bad.id)]
    assert other_bad.saved_update_fields == []


@pytest.mark.unit
def test_expected_runtime_ids_mismatch_refuses_to_write(monkeypatch):
    agent_id = uuid.uuid4()
    rt_bad = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::BAD",
    )
    agent = SimpleNamespace(id=agent_id, provider="vapi")
    _patch_models(
        monkeypatch, agents=[agent], runtimes=[rt_bad], unreadable_ids=[rt_bad.id]
    )

    with pytest.raises(UnreadableCredentialsResetError, match="expected runtime IDs"):
        reset_unreadable_agent_credentials(
            agent_id, apply=True, expected_runtime_ids=[str(uuid.uuid4())]
        )
    assert rt_bad.saved_update_fields == []


@pytest.mark.unit
def test_management_command_defaults_to_dry_run_and_never_logs_secrets(
    monkeypatch, caplog
):
    agent_id = uuid.uuid4()
    rt_bad = _FakeRuntime(
        runtime_id=uuid.uuid4(),
        agent_definition_id=agent_id,
        agent_version_id=uuid.uuid4(),
        credential_blob="enc::TOP_SECRET_VALUE",
    )
    agent = SimpleNamespace(id=agent_id, provider="livekit")
    _patch_models(
        monkeypatch, agents=[agent], runtimes=[rt_bad], unreadable_ids=[rt_bad.id]
    )

    out = io.StringIO()
    with caplog.at_level(logging.INFO):
        call_command(
            "reset_unreadable_agent_credentials",
            "--agent-id",
            str(agent_id),
            stdout=out,
        )
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is True
    assert payload["applied"] is False
    assert payload["cleared_runtime_ids"] == []
    assert "TOP_SECRET_VALUE" not in out.getvalue()
    assert "TOP_SECRET_VALUE" not in caplog.text

    out_apply = io.StringIO()
    call_command(
        "reset_unreadable_agent_credentials",
        "--agent-id",
        str(agent_id),
        "--confirm",
        stdout=out_apply,
    )
    payload_apply = json.loads(out_apply.getvalue())
    assert payload_apply["dry_run"] is False
    assert payload_apply["applied"] is True
    assert payload_apply["cleared_runtime_ids"] == [str(rt_bad.id)]
