# ruff: noqa: F811
"""The settled-entries stream gives every tool spend its own requestId.

EE keys receipts by (faOrgId, requestId): a tool entry must never reuse the
model call's requestId. Its id is the ledger's tool key when that matches the
contract identifier pattern, otherwise ``tool:`` + the lowercase sha256 hex of
the key; it is the same on every replay and recovery.
"""

import hashlib
import json
import re

import pytest

from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    T0,
    _drain,
    _spend,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

IDENTIFIER = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")


def _tool_row(ledger, org, request_id, key, n):
    from datetime import timedelta

    return ledger.ManagedCreditEntry.objects.create(
        organization=org,
        kind="spend",
        amount_micros=-5250,
        idempotency_key=key,
        request_id=request_id,
        source_kind="tool_call",
        source_ref=key.rsplit(":", 1)[-1],
        product="tool",
        dimension="web_search",
        occurred_at=T0 - timedelta(minutes=9) + timedelta(seconds=n),
    )


def test_a_model_spend_and_two_tool_spends_of_one_request_get_three_request_ids(
    ledger, organization, ee, consumer, clock
):
    model = _spend(ledger, organization, 1)
    _tool_row(ledger, organization, model.request_id, f"tool:{organization.pk}:t1", 2)
    _tool_row(ledger, organization, model.request_id, f"tool:{organization.pk}:t2", 3)

    entries, _ = _drain(ee, organization)

    request_ids = [entry["requestId"] for entry in entries]
    assert len(entries) == 3 and len(set(request_ids)) == 3
    assert model.request_id in request_ids
    assert f"tool:{organization.pk}:t1" in request_ids


def test_an_odd_or_overlong_tool_key_gets_the_sha256_form():
    # The ledger's own tool keys always fit the pattern; the helper is the
    # fallback the contract names for any other key.
    for odd in ("tool:org:a b#c", "tool:" + "x" * 230, "tool:org:\u00e9"):
        assert (
            stream.tool_request_id(odd)
            == "tool:" + hashlib.sha256(odd.encode()).hexdigest()
        )
        assert IDENTIFIER.fullmatch(stream.tool_request_id(odd))
    fine = "tool:00000000-0000-0000-0000-000000000001:web_search.1"
    assert stream.tool_request_id(fine) == fine


def test_a_tool_entry_is_byte_identical_every_time_it_is_built(
    ledger, organization, ee, consumer, clock
):
    model = _spend(ledger, organization, 1)
    tool = _tool_row(
        ledger, organization, model.request_id, f"tool:{organization.pk}:t1", 2
    )
    row = ledger.ManagedCreditEntry.objects.get(pk=tool.pk)

    first = stream._entry(row, 7, consumer, None)
    again = stream._entry(
        ledger.ManagedCreditEntry.objects.get(pk=tool.pk), 7, consumer, None
    )

    assert json.dumps(first, sort_keys=True) == json.dumps(again, sort_keys=True)
    assert first["requestId"] != model.request_id
