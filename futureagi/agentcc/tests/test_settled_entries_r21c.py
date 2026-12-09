# ruff: noqa: F401, F811
"""FA-8: the r2.1c settled-entry arm (deployment provenance).

One-key contract r2.1c adds one optional field to a settled entry:
``provenance.deployment`` ({deploymentId, revision?}) on workspace provenance
whose settled call was authorised by a deployment grant. Pinned here:

- a consumer moves r2.1b -> r2.1c only through the explicit re-provisioning
  call, which starts a new epoch (older cursors are superseded);
- a consumer at r2.1c gets SettledWalletEntryR21c: the r2.1b key sets with
  schema ``omega-ee/one-key-settled-entry/v2.1c``; ``deployment`` is present
  only with a deployment subject on the consumer's own workspace provenance,
  and otherwise omitted, never null;
- the subject comes from ``deployment_provenance_for_entry`` alone (the FA-7
  seam, None at this base); an invalid subject is quarantined, never emitted;
- a consumer at r2.1b never receives a v2.1c entry; pages stay byte-stable.
"""

import json
import uuid
from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models.workspace import Workspace
from agentcc.models.settled_entries import (
    AgentccSettledEntriesConsumer,
    AgentccSettledEntryQuarantine,
)
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    CONSUMER,
    EE_ORG,
    ENTRY_OPTIONAL,
    ENTRY_REQUIRED,
    IDENTIFIER,
    PAGE_KEYS,
    _ack,
    _drain,
    _list,
    _ok,
    _recover,
    _refused,
    _spend,
    _subject,
    _value_bytes,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

ENTRY_V21C = "omega-ee/one-key-settled-entry/v2.1c"
ENTRY_V21B = "omega-ee/one-key-settled-entry/v2.1b"


@pytest.fixture
def bound(organization, workspace):
    """A consumer provisioned with one workspace binding, still at r2.1b."""
    return stream.provision_consumer(
        organization,
        subject_org_id=EE_ORG,
        consumer_id=CONSUMER,
        workspace=workspace,
        subject_workspace_id="ee-ws-1",
    )


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        organization=organization, name="Other", created_by=user
    )


@pytest.fixture
def subjects(monkeypatch):
    """Deployment subjects by ledger entry id, served through the FA-7 seam."""
    by_entry = {}

    def lookup(entry):
        return by_entry.get(entry.id)

    monkeypatch.setattr(stream, "deployment_provenance_for_entry", lookup)
    return by_entry


def _at_r21c(consumer):
    return stream.set_contract_revision(consumer, "r2.1c")


# --- the FA-7 seam ---------------------------------------------------------------


def test_the_seam_has_no_deployment_subject_at_this_base(ledger, organization):
    row = _spend(ledger, organization, 1)
    assert stream.deployment_provenance_for_entry(row) is None


# --- explicit re-provisioning --------------------------------------------------------


def test_reprovisioning_to_r21c_is_explicit_and_starts_a_new_epoch(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _, live = _drain(ee, organization)
    consumer.refresh_from_db()
    epoch = consumer.epoch
    assert consumer.has_progress

    moved = _at_r21c(consumer)

    assert moved.contract_revision == "r2.1c"
    assert moved.epoch == epoch + 1
    assert moved.checkpoint_sequence == 0
    assert moved.pending_page_id == "" and moved.pending_cursor == ""
    # Cursors of the earlier epoch are superseded, never answered at r2.1c.
    _refused(_list(ee, organization, live), "cursor_superseded", 409)
    # The new epoch starts at bootstrap and replays the stream as v2.1c.
    page = _ok(_list(ee, organization, None))
    assert [entry["schema"] for entry in page["entries"]] == [ENTRY_V21C]
    assert page["entries"][0]["sequence"] == "1"

    # Provisioning again never moves the revision back implicitly.
    again = stream.provision_consumer(
        organization, subject_org_id=EE_ORG, consumer_id=CONSUMER
    )
    assert again.contract_revision == "r2.1c" and again.epoch == epoch + 1


def test_reprovisioning_to_the_recorded_revision_changes_nothing(
    organization, consumer
):
    epoch = consumer.epoch
    assert stream.set_contract_revision(consumer, "r2.1b").epoch == epoch
    moved = _at_r21c(consumer)
    assert stream.set_contract_revision(moved, "r2.1c").epoch == epoch + 1
    with pytest.raises(ValueError):
        stream.set_contract_revision(moved, "r9")
    moved.refresh_from_db()
    assert moved.contract_revision == "r2.1c" and moved.epoch == epoch + 1


def test_operator_command_moves_a_consumer_to_r21c(organization, consumer):
    out = StringIO()
    call_command(
        "agentcc_settled_entries_consumer",
        "set-revision",
        "--consumer-id",
        CONSUMER,
        "--revision",
        "r2.1c",
        stdout=out,
    )
    described = json.loads(out.getvalue())
    assert described["contract_revision"] == "r2.1c"
    assert described["epoch"] == consumer.epoch + 1


def test_a_consumer_at_a_revision_this_build_does_not_serve_is_unavailable(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    AgentccSettledEntriesConsumer.objects.filter(pk=consumer.pk).update(
        contract_revision="r9"
    )
    response = _list(ee, organization, None)
    _refused(response, "settled_entries_unavailable", 503, applied="no")
    assert b"settled-entry" not in response.content


# --- SettledWalletEntryR21c ---------------------------------------------------------


def test_r21c_entries_keep_the_r21b_key_sets_and_omit_deployment_without_a_subject(
    ledger, organization, workspace, other_workspace, ee, bound, clock
):
    _at_r21c(bound)
    _spend(ledger, organization, 1, workspace=workspace)
    _spend(ledger, organization, 2, workspace=other_workspace)
    _spend(ledger, organization, 3)

    response = _list(ee, organization, None)
    page = _ok(response)
    own, other, unknown = page["entries"]

    assert set(page) == PAGE_KEYS
    for entry in (own, other, unknown):
        assert entry["schema"] == ENTRY_V21C
        assert ENTRY_REQUIRED <= set(entry) <= ENTRY_REQUIRED | ENTRY_OPTIONAL
    assert set(own["provenance"]) == {"kind", "binding", "evidenceRef"}
    assert own["provenance"]["kind"] == "workspace"
    assert own["provenance"]["binding"]["workspaceId"] == "ee-ws-1"
    assert set(other["provenance"]) == {"kind", "evidenceRef"}
    assert unknown["provenance"] == {"kind": "unknown"}
    # Omitted, never null.
    assert b"deployment" not in response.content
    assert b"null" not in _value_bytes(response).encode()


def test_deployment_is_present_only_on_own_workspace_provenance_with_a_subject(
    ledger, organization, workspace, other_workspace, ee, bound, clock, subjects
):
    _at_r21c(bound)
    granted = _spend(ledger, organization, 1, workspace=workspace)
    unrevised = _spend(ledger, organization, 2, workspace=workspace)
    plain = _spend(ledger, organization, 3, workspace=workspace)
    elsewhere = _spend(ledger, organization, 4, workspace=other_workspace)
    nowhere = _spend(ledger, organization, 5)
    subjects[granted.id] = {"deploymentId": "dep-1", "revision": 3}
    subjects[unrevised.id] = {"deploymentId": "dep-2"}
    subjects[elsewhere.id] = {"deploymentId": "dep-3", "revision": 1}
    subjects[nowhere.id] = {"deploymentId": "dep-4", "revision": 1}

    entries = _ok(_list(ee, organization, None))["entries"]
    by_id = {entry["entryId"]: entry for entry in entries}

    first = by_id[str(granted.id)]["provenance"]
    assert set(first) == {"kind", "binding", "evidenceRef", "deployment"}
    assert first["deployment"] == {"deploymentId": "dep-1", "revision": 3}
    second = by_id[str(unrevised.id)]["provenance"]
    assert second["deployment"] == {"deploymentId": "dep-2"}
    assert "deployment" not in by_id[str(plain.id)]["provenance"]
    # Only workspace provenance carries a deployment: never another binding's.
    assert "deployment" not in by_id[str(elsewhere.id)]["provenance"]
    assert by_id[str(nowhere.id)]["provenance"] == {"kind": "unknown"}
    assert "dep-3" not in json.dumps(entries) and "dep-4" not in json.dumps(entries)


@pytest.mark.parametrize(
    "subject",
    [
        {"deploymentId": "not an identifier"},
        {"deploymentId": ""},
        {"deploymentId": "d" * 201},
        {"deploymentId": 7},
        {"revision": 1},
        {"deploymentId": "dep-1", "revision": 0},
        {"deploymentId": "dep-1", "revision": -1},
        {"deploymentId": "dep-1", "revision": 2**53},
        {"deploymentId": "dep-1", "revision": True},
        {"deploymentId": "dep-1", "revision": 1.0},
        {"deploymentId": "dep-1", "revision": "3"},
        {"deploymentId": "dep-1", "revision": None},
        {"deploymentId": "dep-1", "workspaceId": "x"},
        "dep-1",
    ],
)
def test_an_invalid_deployment_subject_is_quarantined_never_emitted(
    ledger, organization, workspace, ee, bound, clock, subjects, subject
):
    _at_r21c(bound)
    bad = _spend(ledger, organization, 1, workspace=workspace)
    good = _spend(ledger, organization, 2, workspace=workspace)
    subjects[bad.id] = subject
    subjects[good.id] = {"deploymentId": "dep-ok", "revision": 2**53 - 1}

    response = _list(ee, organization, None)
    (entry,) = _ok(response)["entries"]

    assert entry["entryId"] == str(good.id) and entry["sequence"] == "1"
    assert entry["provenance"]["deployment"] == {
        "deploymentId": "dep-ok",
        "revision": 2**53 - 1,
    }
    assert str(bad.id) not in response.content.decode()
    quarantined = AgentccSettledEntryQuarantine.objects.get(entry_id=bad.id)
    assert quarantined.reason == "deployment"


# --- an r2.1b consumer never sees v2.1c ------------------------------------------------


def test_an_r21b_consumer_never_receives_a_v21c_entry(
    ledger, organization, workspace, ee, bound, clock, subjects
):
    granted = _spend(ledger, organization, 1, workspace=workspace)
    subjects[granted.id] = {"deploymentId": "dep-1", "revision": 3}

    response = _list(ee, organization, None)
    (entry,) = _ok(response)["entries"]

    assert entry["schema"] == ENTRY_V21B
    assert set(entry["provenance"]) == {"kind", "binding", "evidenceRef"}
    assert b"v2.1c" not in response.content
    assert b"deployment" not in response.content
    assert b"dep-1" not in response.content


# --- byte stability ------------------------------------------------------------------------


def test_r21c_pages_are_byte_stable(
    ledger, organization, workspace, ee, bound, clock, subjects
):
    _at_r21c(bound)
    for n in (1, 2, 3):
        row = _spend(ledger, organization, n, workspace=workspace)
        if n != 2:
            subjects[row.id] = {"deploymentId": f"dep-{n}", "revision": n}

    first = _list(ee, organization, None)
    page = _ok(first)
    again = _list(ee, organization, page["cursor"])
    bootstrap_again = _list(ee, organization, None)
    assert _value_bytes(again) == _value_bytes(first)
    assert _value_bytes(bootstrap_again) == _value_bytes(first)

    acked = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    # An ACKed page stays readable with the same bytes.
    assert _value_bytes(_list(ee, organization, page["cursor"])) == _value_bytes(first)

    # A full replay rebuilds the very same entries.
    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    replay = _ok(_list(ee, organization, recovery["cursor"]))
    assert json.dumps(replay["entries"]) == json.dumps(page["entries"])
    assert acked["replayed"] is False


def test_a_pending_v21b_page_is_never_answered_after_the_move(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    pending = _ok(_list(ee, organization, None))
    assert pending["entries"][0]["schema"] == ENTRY_V21B

    _at_r21c(consumer)

    _refused(
        _ack(ee, organization, pending["cursor"], pending["pageId"]),
        "cursor_superseded",
        409,
    )
    _refused(_list(ee, organization, pending["cursor"]), "cursor_superseded", 409)
    fresh = _ok(_list(ee, organization, None))
    assert fresh["cursor"] != pending["cursor"]
    assert [entry["schema"] for entry in fresh["entries"]] == [ENTRY_V21C]


def test_moving_back_to_r21b_starts_another_epoch_without_deployment(
    ledger, organization, workspace, ee, bound, clock, subjects
):
    granted = _spend(ledger, organization, 1, workspace=workspace)
    subjects[granted.id] = {"deploymentId": "dep-1", "revision": 3}
    moved = _at_r21c(bound)
    at_r21c = _ok(_list(ee, organization, None))
    assert at_r21c["entries"][0]["provenance"]["deployment"]["deploymentId"] == "dep-1"

    epoch = moved.epoch
    back = stream.set_contract_revision(moved, "r2.1b")

    assert back.contract_revision == "r2.1b" and back.epoch == epoch + 1
    _refused(_list(ee, organization, at_r21c["cursor"]), "cursor_superseded", 409)
    response = _list(ee, organization, None)
    (entry,) = _ok(response)["entries"]
    assert entry["schema"] == ENTRY_V21B
    assert b"deployment" not in response.content and b"v2.1c" not in response.content
