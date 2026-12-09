"""FA-8a: the r2.1b settled-entry stream FA serves to EE.

One test (or a small group) per rule of the one-key contract r2.1b section
"FA-mediated settled-entry delivery": the exact wire shape EE's strict decoder
accepts, subject authentication before any cursor lookup, bootstrap-only null
cursors, byte-stable pinned pages and expiry, contiguous ACK with no partial
or out-of-order ACK, next cursors that exist only after ACK, retained cursor
tombstones and epochs, outage as unavailable, the 100-entry page limit,
provenance only for the caller's own binding, stable per-organization
sequences, explicit full-replay recovery and the consumer's recorded contract
revision. Ledger rows are real managed-credit ledger rows (enterprise ledger).
"""

import hashlib
import importlib
import importlib.util
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from django.db import DatabaseError
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models.mcp_service_provisioning import AgentccEEServiceCredential
from agentcc.models.settled_entries import AgentccSettledEntriesConsumer
from agentcc.services import settled_entries as stream

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

LIST = "/agentcc/managed-credits/settled-entries/"
ACK = LIST + "ack/"
RECOVER = LIST + "recover/"

EE_ORG = "ee-org-1"
CONSUMER = "projector-1"
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

ENTRY_REQUIRED = {
    "schema",
    "faOrgId",
    "requestId",
    "entryId",
    "sequence",
    "reservationId",
    "settlementId",
    "settledAtMs",
    "reservedMax",
    "actual",
    "released",
    "chargePolicy",
    "provenance",
}
ENTRY_OPTIONAL = {"priced", "units", "gatewayReported"}
PAGE_KEYS = {
    "schema",
    "subject",
    "consumer",
    "pageId",
    "cursor",
    "mode",
    "entries",
    "afterSequence",
    "throughSequence",
    "highWaterSequence",
    "caughtUp",
    "createdAtMs",
    "expiresAtMs",
}
ACK_KEYS = {
    "pageId",
    "cursor",
    "nextCursor",
    "ackedThroughSequence",
    "ackedAtMs",
    "recovery",
    "replayed",
}
RECOVERY_KEYS = {
    "recoveryId",
    "cursor",
    "replayFromSequence",
    "coversThroughSequence",
    "createdAtMs",
    "expiresAtMs",
    "replayed",
}
IDENTIFIER = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")
SEQUENCE = re.compile(r"^(0|[1-9][0-9]*)$")
CURSOR = re.compile(r"^[\x20-\x7e]{1,512}$")


# --- fixtures -----------------------------------------------------------------


LEDGER_MODULE = "ee.usage.services.managed_credits"


def load_ledger():
    """The enterprise ledger. Skips only when it is absent from this build; a
    build that has it but cannot import it fails every test that needs it."""
    try:
        present = importlib.util.find_spec("ee") is not None
    except (ImportError, ValueError):
        present = False
    if not present:
        pytest.skip("the enterprise managed-credit ledger is not in this build")
    return importlib.import_module(LEDGER_MODULE)


@pytest.fixture
def ledger():
    return load_ledger()


@pytest.fixture(autouse=True)
def provisioning_on(settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True


class Clock:
    def __init__(self):
        self.at = T0

    def __call__(self):
        return self.at

    def advance(self, **delta):
        self.at += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch):
    now = Clock()
    monkeypatch.setattr(stream, "_now", now)
    return now


def _client_for(org):
    secret = "secret-" + uuid.uuid4().hex
    credential = AgentccEEServiceCredential.objects.create(
        organization=org,
        api_key="ees_" + uuid.uuid4().hex[:24],
        secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=credential.api_key, HTTP_X_SECRET_KEY=secret)
    return client


@pytest.fixture
def ee(organization):
    return _client_for(organization)


@pytest.fixture
def consumer(organization):
    return stream.provision_consumer(
        organization, subject_org_id=EE_ORG, consumer_id=CONSUMER
    )


def _subject(org, alias=EE_ORG):
    return {"orgId": alias, "faOrgId": str(org.pk)}


def _spend(ledger, org, n, *, micros=1250, workspace=None, **fields):
    return ledger.ManagedCreditEntry.objects.create(
        organization=org,
        kind="spend",
        amount_micros=-micros,
        idempotency_key=f"spend:req-{org.pk.hex[:8]}-{n}",
        request_id=f"req-{org.pk.hex[:8]}-{n}",
        occurred_at=T0 - timedelta(minutes=10) + timedelta(seconds=n),
        workspace_id=workspace.pk if workspace else None,
        **fields,
    )


def _post(client, path, body):
    return client.post(path, data=json.dumps(body), content_type="application/json")


def _list(client, org, cursor, alias=EE_ORG):
    return _post(client, LIST, {"subject": _subject(org, alias), "cursor": cursor})


def _ack(client, org, cursor, page_id, alias=EE_ORG):
    return _post(
        client,
        ACK,
        {"subject": _subject(org, alias), "cursor": cursor, "pageId": page_id},
    )


def _recover(client, org, recovery_id, reason, alias=EE_ORG):
    return _post(
        client,
        RECOVER,
        {"subject": _subject(org, alias), "recoveryId": recovery_id, "reason": reason},
    )


def _ok(response):
    assert response.status_code == 200, response.content
    body = json.loads(response.content)
    assert set(body) == {"kind", "value"} and body["kind"] == "ok"
    return body["value"]


def _value_bytes(response):
    """The answer's value as sent, for byte-stability checks."""
    raw = response.content.decode()
    prefix = '{"kind":"ok","value":'
    assert raw.startswith(prefix) and raw.endswith("}"), raw
    return raw[len(prefix) : -1]


def _refused(response, code, status, **extra):
    assert response.status_code == status, response.content
    body = json.loads(response.content)
    assert body == {
        "kind": "refused",
        "refusal": {"code": code, "httpStatus": status, **extra},
    }


def _drain(client, org, cursor=None):
    """Read and ACK pages until caught up; returns every entry and the live cursor."""
    entries = []
    while True:
        page = _ok(_list(client, org, cursor))
        entries.extend(page["entries"])
        ack = _ok(_ack(client, org, page["cursor"], page["pageId"]))
        cursor = ack["nextCursor"]
        if page["caughtUp"]:
            return entries, cursor


# --- 3. strictness: exact key sets --------------------------------------------


def test_page_and_entry_carry_exactly_the_contract_keys(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _spend(ledger, organization, 2, micros=0)

    page = _ok(_list(ee, organization, None))

    assert set(page) == PAGE_KEYS
    assert page["schema"] == "omega-ee/one-key-settled-page/v2.1b"
    assert page["subject"] == _subject(organization)
    assert page["consumer"] == {"consumerId": CONSUMER}
    assert page["mode"] == {"kind": "live"}
    assert page["afterSequence"] == "0"
    assert IDENTIFIER.match(page["pageId"]) and CURSOR.match(page["cursor"])
    assert page["expiresAtMs"] > page["createdAtMs"]
    assert len(page["entries"]) == 2
    for entry in page["entries"]:
        assert ENTRY_REQUIRED <= set(entry) <= ENTRY_REQUIRED | ENTRY_OPTIONAL
        assert None not in entry.values()
        assert entry["schema"] == "omega-ee/one-key-settled-entry/v2.1b"
        assert entry["faOrgId"] == str(organization.pk)
        assert SEQUENCE.match(entry["sequence"])
        for key in ("requestId", "entryId", "reservationId", "settlementId"):
            assert IDENTIFIER.match(entry[key]), key
        for key in ("reservedMax", "actual", "released"):
            assert set(entry[key]) == {"unit", "micros"}
            assert entry[key]["unit"] == "usd_micros"
            assert isinstance(entry[key]["micros"], int) and entry[key]["micros"] >= 0
        assert entry["chargePolicy"]["mode"] == "charged"
        assert set(entry["chargePolicy"]) == {"mode", "policyRef"}
        assert entry["provenance"] == {"kind": "unknown"}
        assert "deployment" not in json.dumps(entry)
    # A zero-amount settlement is still a terminal row, not a release.
    assert [e["actual"]["micros"] for e in page["entries"]] == [1250, 0]
    assert page["throughSequence"] == page["entries"][-1]["sequence"]


def test_only_settled_spend_rows_are_published(
    ledger, organization, ee, consumer, clock
):
    spend = _spend(ledger, organization, 1)
    for kind, micros in (("grant", 5000), ("topup", 7000), ("refund", 100)):
        ledger.ManagedCreditEntry.objects.create(
            organization=organization,
            kind=kind,
            amount_micros=micros,
            idempotency_key=f"{kind}:{uuid.uuid4()}",
            occurred_at=T0,
        )

    page = _ok(_list(ee, organization, None))

    assert [e["entryId"] for e in page["entries"]] == [str(spend.pk)]


def test_ack_and_recovery_answers_carry_exactly_the_contract_keys(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    ack = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    assert set(ack) == ACK_KEYS
    assert ack["recovery"] == {"kind": "none"}
    assert ack["replayed"] is False
    assert ack["ackedThroughSequence"] == page["throughSequence"]

    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    assert set(recovery) == RECOVERY_KEYS
    assert recovery["replayFromSequence"] == "0"
    assert recovery["replayed"] is False


# --- authenticate WalletSubject before any cursor lookup ----------------------


def test_subject_is_authenticated_before_any_cursor_lookup(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))

    other = Organization.objects.create(name="Other org")
    # Right credential, but a subject naming another FA org or an alias that
    # was never provisioned: refused before the cursor is looked at.
    wrong_fa = {"orgId": EE_ORG, "faOrgId": str(other.pk)}
    _refused(
        _post(ee, LIST, {"subject": wrong_fa, "cursor": page["cursor"]}),
        "subject_mismatch",
        403,
    )
    _refused(
        _list(ee, organization, "no-such-cursor", alias="ee-org-2"),
        "subject_mismatch",
        403,
    )
    _refused(
        _ack(ee, organization, page["cursor"], page["pageId"], alias="ee-org-2"),
        "subject_mismatch",
        403,
    )

    # No credential, or a wrong secret, gets the same refusal.
    _refused(_list(APIClient(), organization, page["cursor"]), "subject_mismatch", 403)
    bad = APIClient()
    bad.credentials(HTTP_X_API_KEY="ees_nope", HTTP_X_SECRET_KEY="nope")
    _refused(_list(bad, organization, None), "subject_mismatch", 403)


def test_foreign_cursor_is_subject_mismatch_not_existence(
    ledger, organization, ee, consumer, clock
):
    other = Organization.objects.create(name="Other org")
    stream.provision_consumer(
        other, subject_org_id="ee-org-9", consumer_id="projector-9"
    )
    other_ee = _client_for(other)
    _spend(ledger, other, 1)
    foreign = _ok(_list(other_ee, other, None, alias="ee-org-9"))

    _refused(_list(ee, organization, foreign["cursor"]), "subject_mismatch", 403)
    _refused(
        _ack(ee, organization, foreign["cursor"], foreign["pageId"]),
        "subject_mismatch",
        403,
    )


# --- null is bootstrap-only ----------------------------------------------------


def test_null_cursor_is_bootstrap_only(ledger, organization, ee, consumer, clock):
    _spend(ledger, organization, 1)
    first = _list(ee, organization, None)
    page = _ok(first)

    # While un-ACKed, repeating null returns the identical pinned page.
    assert _value_bytes(_list(ee, organization, None)) == _value_bytes(first)
    # The canonical locator works too, with the same bytes.
    assert _value_bytes(_list(ee, organization, page["cursor"])) == _value_bytes(first)

    _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    _refused(_list(ee, organization, None), "cursor_required", 409)


# --- un-ACKed pages are byte-stable until expiry, then cursor_expired ---------


def test_unacked_page_is_byte_stable_until_expiry_then_expired(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    first = _list(ee, organization, None)
    page = _ok(first)

    _spend(ledger, organization, 2)  # settles after the page was pinned
    clock.advance(minutes=1)
    again = _list(ee, organization, page["cursor"])
    assert _value_bytes(again) == _value_bytes(first)
    assert len(_ok(again)["entries"]) == 1

    clock.at = datetime.fromtimestamp(page["expiresAtMs"] / 1000, tz=UTC)
    _refused(
        _list(ee, organization, page["cursor"]),
        "cursor_expired",
        410,
        recoveryRequired=True,
    )
    # No ACK is committed at expiry either.
    _refused(
        _ack(ee, organization, page["cursor"], page["pageId"]),
        "cursor_expired",
        410,
        recoveryRequired=True,
    )
    consumer.refresh_from_db()
    assert consumer.checkpoint_sequence == 0


# --- no partial-page ACK; wrong page/order is ack_conflict --------------------


def test_wrong_page_or_order_is_ack_conflict(ledger, organization, ee, consumer, clock):
    for n in range(1, 4):
        _spend(ledger, organization, n)
    first = _ok(_list(ee, organization, None))

    _refused(
        _ack(ee, organization, first["cursor"], "page-that-is-not-this-one"),
        "ack_conflict",
        409,
    )

    ack = _ok(_ack(ee, organization, first["cursor"], first["pageId"]))
    _spend(ledger, organization, 4)
    second = _ok(_list(ee, organization, ack["nextCursor"]))
    # The first page's id against the second page's cursor.
    _refused(
        _ack(ee, organization, second["cursor"], first["pageId"]), "ack_conflict", 409
    )
    # ACK moves exactly to the page's end; there is no partial ACK input.
    response = _post(
        ee,
        ACK,
        {
            "subject": _subject(organization),
            "cursor": second["cursor"],
            "pageId": second["pageId"],
            "throughSequence": first["throughSequence"],
        },
    )
    _refused(response, "settled_entries_request_invalid", 400)


def test_duplicate_ack_replays_original_fields(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    ack = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    _spend(ledger, organization, 2)
    later = _ok(_list(ee, organization, ack["nextCursor"]))
    _ok(_ack(ee, organization, later["cursor"], later["pageId"]))

    clock.advance(minutes=5)
    replay = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    assert replay == {**ack, "replayed": True}
    consumer.refresh_from_db()
    assert consumer.checkpoint_sequence == int(later["throughSequence"])
    # Replaying an ACKed, retained page returns its bytes too.
    assert _ok(_list(ee, organization, page["cursor"])) == page


# --- the next cursor is unusable before ACK ------------------------------------


def test_new_rows_appear_only_on_the_next_cursor_after_ack(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    assert "nextCursor" not in page
    _spend(ledger, organization, 2)
    assert len(_ok(_list(ee, organization, page["cursor"]))["entries"]) == 1

    ack = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    assert ack["nextCursor"] != page["cursor"]
    nxt = _ok(_list(ee, organization, ack["nextCursor"]))
    assert nxt["afterSequence"] == page["throughSequence"]
    assert [e["requestId"] for e in nxt["entries"]] == [
        f"req-{organization.pk.hex[:8]}-2"
    ]
    assert nxt["cursor"] == ack["nextCursor"]


# --- tombstones, unknown tokens, older epochs -----------------------------------


def test_unknown_token_is_cursor_invalid(ledger, organization, ee, consumer, clock):
    _refused(_list(ee, organization, "sec1.made-up-token"), "cursor_invalid", 400)
    _refused(
        _ack(ee, organization, "sec1.made-up-token", "page-x"), "cursor_invalid", 400
    )
    _refused(_list(ee, organization, ""), "cursor_invalid", 400)


def test_expired_cursor_is_retained_and_older_epochs_are_superseded(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    clock.advance(days=30)
    # The tombstone outlives expiry: still cursor_expired, never cursor_invalid.
    _refused(
        _list(ee, organization, page["cursor"]),
        "cursor_expired",
        410,
        recoveryRequired=True,
    )

    recovery = _ok(
        _recover(
            ee,
            organization,
            "rec-1",
            {"kind": "cursor_expired", "cursor": page["cursor"]},
        )
    )
    assert recovery["cursor"] != page["cursor"]
    _refused(_list(ee, organization, page["cursor"]), "cursor_superseded", 409)
    _refused(
        _ack(ee, organization, page["cursor"], page["pageId"]), "cursor_superseded", 409
    )


# --- store outage is unavailable, never absence --------------------------------


def test_store_outage_is_unavailable_not_absence(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))

    with mock.patch.object(
        stream, "_find_consumer", side_effect=DatabaseError("connection reset")
    ):
        _refused(
            _list(ee, organization, page["cursor"]),
            "settled_entries_unavailable",
            503,
            applied="no",
        )
        _refused(
            _ack(ee, organization, page["cursor"], page["pageId"]),
            "settled_entries_unavailable",
            503,
            applied="no",
        )
    # Nothing moved.
    assert _ok(_list(ee, organization, page["cursor"])) == page

    # A fresh cursor needs the ledger; without it the answer is unavailable,
    # not an empty page, and the cursor still serves once the ledger is back.
    ack = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    _spend(ledger, organization, 2)
    with mock.patch.object(stream, "_ledger", side_effect=stream.LedgerUnavailable()):
        _refused(
            _list(ee, organization, ack["nextCursor"]),
            "settled_entries_unavailable",
            503,
            applied="no",
        )
    assert len(_ok(_list(ee, organization, ack["nextCursor"]))["entries"]) == 1


# --- page limit -----------------------------------------------------------------


def test_page_limit_is_100_and_pages_are_contiguous(
    ledger, organization, ee, consumer, clock
):
    assert stream.SETTLED_ENTRIES_PAGE_LIMIT_R21B == 100
    for n in range(1, 151):
        _spend(ledger, organization, n)

    first = _ok(_list(ee, organization, None))
    assert len(first["entries"]) == 100
    assert first["caughtUp"] is False
    assert first["throughSequence"] == first["entries"][-1]["sequence"]
    assert int(first["highWaterSequence"]) >= int(first["throughSequence"])

    ack = _ok(_ack(ee, organization, first["cursor"], first["pageId"]))
    second = _ok(_list(ee, organization, ack["nextCursor"]))
    assert len(second["entries"]) == 50
    assert second["caughtUp"] is True
    assert second["afterSequence"] == first["throughSequence"]

    ack = _ok(_ack(ee, organization, second["cursor"], second["pageId"]))
    empty = _ok(_list(ee, organization, ack["nextCursor"]))
    assert empty["entries"] == [] and empty["caughtUp"] is True
    assert (
        empty["throughSequence"] == empty["afterSequence"] == second["throughSequence"]
    )
    # Empty pages are pinned and ACKed too.
    assert (
        _ok(_ack(ee, organization, empty["cursor"], empty["pageId"]))["replayed"]
        is False
    )


# --- provenance only for a binding permitted to the caller ----------------------


def test_provenance_workspace_only_for_the_consumers_own_binding(
    ledger, organization, user, workspace, ee, clock
):
    bound = stream.provision_consumer(
        organization,
        subject_org_id=EE_ORG,
        consumer_id=CONSUMER,
        workspace=workspace,
        subject_workspace_id="ee-ws-1",
    )
    other_ws = Workspace.objects.create(
        organization=organization, name="Other", created_by=user
    )
    _spend(ledger, organization, 1, workspace=workspace)
    _spend(ledger, organization, 2, workspace=other_ws)
    _spend(ledger, organization, 3)

    first, second, third = _ok(_list(ee, organization, None))["entries"]

    assert first["provenance"]["kind"] == "workspace"
    assert set(first["provenance"]) == {"kind", "binding", "evidenceRef"}
    assert first["provenance"]["binding"] == {
        "orgId": EE_ORG,
        "faOrgId": str(organization.pk),
        "workspaceId": "ee-ws-1",
        "faWorkspaceId": str(workspace.pk),
    }
    assert IDENTIFIER.match(first["provenance"]["evidenceRef"])
    assert set(second["provenance"]) == {"kind", "evidenceRef"}
    assert second["provenance"]["kind"] == "other_workspace_or_product"
    assert str(other_ws.pk) not in json.dumps(second)
    assert third["provenance"] == {"kind": "unknown"}
    assert bound.contract_revision == "r2.1b"


def test_unbound_consumer_never_gets_a_workspace_binding(
    ledger, organization, workspace, ee, consumer, clock
):
    _spend(ledger, organization, 1, workspace=workspace)
    (entry,) = _ok(_list(ee, organization, None))["entries"]
    assert entry["provenance"] == {"kind": "unknown"}


# --- sequence monotonic and stable per consumer --------------------------------


def test_sequences_are_monotonic_stable_and_per_organization(
    ledger, organization, ee, consumer, clock
):
    other = Organization.objects.create(name="Other org")
    for n in range(1, 4):
        _spend(ledger, organization, n)
        _spend(ledger, other, n)

    entries, cursor = _drain(ee, organization)
    sequences = [int(e["sequence"]) for e in entries]
    assert sequences == sorted(set(sequences)) and len(sequences) == 3
    assert {e["faOrgId"] for e in entries} == {str(organization.pk)}

    _spend(ledger, organization, 4)
    more, _ = _drain(ee, organization, cursor)
    assert int(more[0]["sequence"]) > sequences[-1]

    # A full replay after recovery gives every row its original sequence.
    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    replayed, _ = _drain(ee, organization, recovery["cursor"])
    original = {e["entryId"]: e for e in entries + more}
    assert {e["entryId"]: e for e in replayed} == original


# --- recovery ------------------------------------------------------------------


def test_recovery_is_explicit_full_replay_then_live_after_the_fence(
    ledger, organization, ee, consumer, clock
):
    for n in range(1, 4):
        _spend(ledger, organization, n)
    entries, _ = _drain(ee, organization)

    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    assert recovery["coversThroughSequence"] == entries[-1]["sequence"]
    assert int(recovery["expiresAtMs"]) > int(recovery["createdAtMs"])
    _spend(ledger, organization, 4)  # settles during recovery

    page = _ok(_list(ee, organization, recovery["cursor"]))
    assert page["mode"] == {
        "kind": "recovery",
        "recoveryId": "rec-1",
        "coversThroughSequence": recovery["coversThroughSequence"],
    }
    assert page["afterSequence"] == "0"
    assert page["highWaterSequence"] == recovery["coversThroughSequence"]
    assert [e["entryId"] for e in page["entries"]] == [e["entryId"] for e in entries]
    assert page["caughtUp"] is True

    ack = _ok(_ack(ee, organization, page["cursor"], page["pageId"]))
    assert ack["recovery"] == {
        "kind": "complete",
        "recoveryId": "rec-1",
        "coversThroughSequence": recovery["coversThroughSequence"],
    }
    live = _ok(_list(ee, organization, ack["nextCursor"]))
    assert live["mode"] == {"kind": "live"}
    assert live["afterSequence"] == recovery["coversThroughSequence"]
    assert [e["requestId"] for e in live["entries"]] == [
        f"req-{organization.pk.hex[:8]}-4"
    ]


def test_recovery_idempotency_and_conflicts(ledger, organization, ee, consumer, clock):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    reason = {"kind": "checkpoint_lost"}

    first = _recover(ee, organization, "rec-1", reason)
    value = _ok(first)
    replay = _ok(_recover(ee, organization, "rec-1", reason))
    assert replay == {**value, "replayed": True}

    page = _ok(_list(ee, organization, value["cursor"]))
    _refused(
        _recover(
            ee,
            organization,
            "rec-1",
            {"kind": "cursor_expired", "cursor": page["cursor"]},
        ),
        "idempotency_conflict",
        409,
    )
    _refused(_recover(ee, organization, "rec-2", reason), "recovery_in_progress", 409)

    # An expired recovery may be replaced explicitly; the old one is superseded.
    clock.at = datetime.fromtimestamp(value["expiresAtMs"] / 1000, tz=UTC)
    _ok(_recover(ee, organization, "rec-2", reason))
    _refused(_recover(ee, organization, "rec-1", reason), "cursor_superseded", 409)


def test_recovery_refusals_mutate_nothing(ledger, organization, ee, consumer, clock):
    _spend(ledger, organization, 1)
    entries, cursor = _drain(ee, organization)
    consumer.refresh_from_db()
    before = (consumer.epoch, consumer.checkpoint_sequence)

    _refused(
        _recover(
            ee,
            organization,
            "rec-1",
            {"kind": "cursor_expired", "cursor": "sec1.unknown"},
        ),
        "cursor_invalid",
        400,
    )
    _refused(
        _recover(ee, organization, "bad id!", {"kind": "checkpoint_lost"}),
        "settled_entries_request_invalid",
        400,
    )
    _refused(
        _recover(ee, organization, "rec-1", {"kind": "rewind"}),
        "settled_entries_request_invalid",
        400,
    )

    # A lost archive row: recovery_history_unavailable, progress untouched.
    with mock.patch.object(stream, "_history_complete", return_value=False):
        _refused(
            _recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}),
            "recovery_history_unavailable",
            503,
            recoveryRequired=True,
        )
    consumer.refresh_from_db()
    assert (consumer.epoch, consumer.checkpoint_sequence) == before
    assert (
        _ok(_list(ee, organization, cursor))["afterSequence"] == entries[-1]["sequence"]
    )


# --- strict request decoding ------------------------------------------------------


def test_requests_are_decoded_strictly(ledger, organization, ee, consumer, clock):
    subject = _subject(organization)
    for body in (
        {"subject": subject},
        {"subject": subject, "cursor": None, "consumerId": "projector-2"},
        {"subject": {**subject, "workspaceId": "x"}, "cursor": None},
        {"subject": subject, "cursor": 7},
    ):
        _refused(_post(ee, LIST, body), "settled_entries_request_invalid", 400)
    response = ee.post(LIST, data="not json", content_type="application/json")
    _refused(response, "settled_entries_request_invalid", 400)


# --- the consumer's contract revision -------------------------------------------


def test_consumer_revision_defaults_to_r21b_and_changes_only_explicitly(
    ledger, organization, ee, consumer, clock
):
    assert consumer.contract_revision == "r2.1b"
    # Re-provisioning the same consumer keeps its recorded revision.
    again = stream.provision_consumer(
        organization, subject_org_id=EE_ORG, consumer_id=CONSUMER
    )
    assert again.pk == consumer.pk and again.contract_revision == "r2.1b"

    _spend(ledger, organization, 1)
    (entry,) = _ok(_list(ee, organization, None))["entries"]
    assert entry["schema"] == "omega-ee/one-key-settled-entry/v2.1b"
    assert "deployment" not in json.dumps(entry)

    # An unknown revision is refused and nothing changes; r2.1c is reached
    # only through the explicit re-provisioning call (FA-8).
    with pytest.raises(ValueError):
        stream.set_contract_revision(consumer, "r9")
    assert (
        AgentccSettledEntriesConsumer.objects.get(pk=consumer.pk).contract_revision
        == "r2.1b"
    )
    assert stream.set_contract_revision(consumer, "r2.1c").contract_revision == "r2.1c"


def test_concurrent_first_reads_share_one_pending_page(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    first = _ok(_list(ee, organization, None))
    second = _ok(_list(_client_for_same(organization, ee), organization, None))
    assert first == second
    consumer.refresh_from_db()
    assert consumer.pending_page_id == first["pageId"]
    assert consumer.pending_cursor == first["cursor"]


def _client_for_same(org, client):
    """A second replica of the same projector: same credential, new client."""
    replica = APIClient()
    replica._credentials = dict(client._credentials)
    return replica


def test_operator_command_provisions_at_r21b_and_moves_revision_explicitly(
    organization, workspace
):
    from io import StringIO

    from django.core.management import call_command
    from django.core.management.base import CommandError

    out = StringIO()
    call_command(
        "agentcc_settled_entries_consumer",
        "provision",
        "--org",
        str(organization.pk),
        "--subject-org-id",
        EE_ORG,
        "--consumer-id",
        CONSUMER,
        "--workspace",
        str(workspace.pk),
        "--subject-workspace-id",
        "ee-ws-1",
        stdout=out,
    )
    described = json.loads(out.getvalue())
    assert described["contract_revision"] == "r2.1b"
    assert described["workspace"] == str(workspace.pk)

    out = StringIO()
    call_command(
        "agentcc_settled_entries_consumer",
        "set-revision",
        "--consumer-id",
        CONSUMER,
        "--revision",
        "r2.1b",
        stdout=out,
    )
    assert json.loads(out.getvalue())["contract_revision"] == "r2.1b"
    with pytest.raises(CommandError):
        call_command(
            "agentcc_settled_entries_consumer",
            "provision",
            "--org",
            str(organization.pk),
            "--subject-org-id",
            EE_ORG,
            "--consumer-id",
            "projector-2",
        )


# --- review regressions ---------------------------------------------------------


def test_reservation_id_is_frozen_at_publication(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    entries, _ = _drain(ee, organization)
    entry_id = uuid.UUID(entries[0]["entryId"])
    # A reservation linked after publication must not change the replayed row.
    with mock.patch.object(
        stream, "_reservations", return_value={entry_id: "late-link"}
    ):
        recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
        replayed, _ = _drain(ee, organization, recovery["cursor"])
    assert replayed == entries


def test_unread_expired_recovery_cursor_can_be_recovered_from(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    first = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    clock.at = datetime.fromtimestamp(first["expiresAtMs"] / 1000, tz=UTC)
    _refused(
        _list(ee, organization, first["cursor"]),
        "cursor_expired",
        410,
        recoveryRequired=True,
    )
    reason = {"kind": "cursor_expired", "cursor": first["cursor"]}
    second = _ok(_recover(ee, organization, "rec-2", reason))
    assert len(_ok(_list(ee, organization, second["cursor"]))["entries"]) == 1


def test_recovery_pages_stay_pinned_until_recovery_expiry(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    page = _ok(_list(ee, organization, recovery["cursor"]))
    assert page["expiresAtMs"] == recovery["expiresAtMs"]
    clock.advance(hours=2)
    assert _ok(_list(ee, organization, recovery["cursor"])) == page


def test_provisioning_switched_off_is_unavailable(
    ledger, organization, ee, consumer, settings
):
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    _refused(
        _list(ee, organization, None), "settled_entries_unavailable", 503, applied="no"
    )


def test_foreign_page_id_in_ack_is_subject_mismatch(
    ledger, organization, ee, consumer, clock
):
    other = Organization.objects.create(name="Other org")
    stream.provision_consumer(
        other, subject_org_id="ee-org-9", consumer_id="projector-9"
    )
    _spend(ledger, other, 1)
    foreign = _ok(_list(_client_for(other), other, None, alias="ee-org-9"))
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    _refused(
        _ack(ee, organization, page["cursor"], foreign["pageId"]),
        "subject_mismatch",
        403,
    )


def test_failed_commit_is_unavailable_with_applied_unknown(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    real_atomic = stream.transaction.atomic

    class LostCommit:
        """The block really ends (its savepoint is released), then the commit
        reports an error, as a lost connection at COMMIT would."""

        def __init__(self):
            self.inner = real_atomic()

        def __enter__(self):
            return self.inner.__enter__()

        def __exit__(self, *exc):
            result = self.inner.__exit__(*exc)
            if exc[0] is None:
                raise DatabaseError("commit lost")
            return result

    with mock.patch.object(stream.transaction, "atomic", LostCommit):
        _refused(
            _ack(ee, organization, page["cursor"], page["pageId"]),
            "settled_entries_unavailable",
            503,
            applied="unknown",
        )
    # The ACK did commit here; retrying the same ACK replays it.
    assert (
        _ok(_ack(ee, organization, page["cursor"], page["pageId"]))["replayed"] is True
    )


def test_replay_is_refused_when_the_binding_changed(
    ledger, organization, workspace, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    AgentccSettledEntriesConsumer.objects.filter(pk=consumer.pk).update(
        workspace=workspace, subject_workspace_id="ee-ws-1"
    )
    _refused(_list(ee, organization, page["cursor"]), "subject_mismatch", 403)
