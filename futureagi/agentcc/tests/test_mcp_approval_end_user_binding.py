"""Unit tests for OME-916: MCP approval summary end_user & approval_id binding.

Verifies that two end users making identical held MCP calls on the same API key
can never cross-match each other's AgentccToolCall record in
mcp_approval_summary._binding / _requested_call / call_view.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit


class _FakeQuerySet:
    """Minimal queryset stand-in supporting chained .filter(), .order_by(), slicing."""

    def __init__(self, rows):
        self._rows = list(rows)

    def filter(self, *args, **kwargs):
        # Honor Q(approval_id__in=...) | Q(approval_id="") and simple field kwargs.
        result = list(self._rows)
        for q in args:
            # Handle the Q(approval_id__in=ids) | Q(approval_id="") disjunct
            children = getattr(q, "children", ())
            allowed_ids = None
            allow_blank = False
            for child in children:
                if isinstance(child, tuple) and len(child) == 2:
                    k, v = child
                    if k == "approval_id__in":
                        allowed_ids = set(v)
                    elif k == "approval_id" and v == "":
                        allow_blank = True
            if allowed_ids is not None:
                result = [
                    r
                    for r in result
                    if (r.approval_id in allowed_ids)
                    or (allow_blank and r.approval_id == "")
                ]
        for key, val in kwargs.items():
            if key == "started_at__gte":
                result = [r for r in result if r.started_at >= val]
            elif key == "started_at__lte":
                result = [r for r in result if r.started_at <= val]
            elif key == "outcome__in":
                result = [r for r in result if r.outcome in val]
            else:
                result = [r for r in result if getattr(r, key, None) == val]
        return _FakeQuerySet(result)

    def order_by(self, *fields):
        return _FakeQuerySet(sorted(self._rows, key=lambda r: (r.started_at, r.pk)))

    def __getitem__(self, item):
        return self._rows[item]

    def __iter__(self):
        return iter(self._rows)


def _make_call(
    *,
    pk,
    organization,
    arguments,
    started_at,
    api_key_id="shared-key-1",
    approval_id="",
    evidence=None,
    outcome="denied",
    error_code="approval_required",
):
    return SimpleNamespace(
        pk=pk,
        organization=organization,
        virtual_server_id="mailgun",
        server_id="mailgun",
        upstream_tool="send_message",
        agent_run_id="run-shared",
        principal_kind="key",
        api_key_id=api_key_id,
        user_id="",
        client_id="",
        started_at=started_at,
        outcome=outcome,
        error_code=error_code,
        approval_id=approval_id,
        arguments=arguments,
        evidence=evidence,
    )


def _make_approval_rec(
    *, approval_id, args_hash, requested_at, expires_at, end_user=None
):
    rec = {
        "approval_id": approval_id,
        "tool": "mailgun/send_message",
        "virtual_server_id": "mailgun",
        "agent_run_id": "run-shared",
        "principal": {"kind": "key", "key_id": "shared-key-1"},
        "args_hash": args_hash,
        "requested_at": requested_at.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    if end_user is not None:
        rec["end_user"] = end_user
    return rec


def test_two_end_users_identical_held_calls_on_shared_api_key_never_cross_match():
    from agentcc.models import AgentccToolCall
    from agentcc.services.mcp_approval_summary import args_fingerprint, call_view

    org = SimpleNamespace(id="org-1")
    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    identical_args = {"to": "billing@example.test", "subject": "Invoice", "amount": 500}
    digest = args_fingerprint(identical_args)

    call_alice = _make_call(
        pk=101,
        organization=org,
        arguments=identical_args,
        started_at=now - timedelta(seconds=10),
        approval_id="",
        evidence={"end_user": "end_user_alice"},
    )
    call_bob = _make_call(
        pk=202,
        organization=org,
        arguments=identical_args,
        started_at=now - timedelta(seconds=5),
        approval_id="",
        evidence={"identity": {"end_user": "end_user_bob"}},
    )

    rec_alice = _make_approval_rec(
        approval_id="apr_alice_1",
        args_hash=digest,
        requested_at=now,
        expires_at=now + timedelta(minutes=10),
        end_user="end_user_alice",
    )
    rec_bob = _make_approval_rec(
        approval_id="apr_bob_2",
        args_hash=digest,
        requested_at=now,
        expires_at=now + timedelta(minutes=10),
        end_user="end_user_bob",
    )

    fake_objects = SimpleNamespace(
        filter=lambda **kw: _FakeQuerySet([call_alice, call_bob]).filter(**kw)
    )
    with patch.object(AgentccToolCall, "objects", fake_objects):
        view_a, _rows_a, matched_a = call_view(org, rec_alice)
        view_b, _rows_b, matched_b = call_view(org, rec_bob)

    assert view_a["approvable"] is True
    assert view_a["call_id"] == 101
    assert matched_a is call_alice

    assert view_b["approvable"] is True
    assert view_b["call_id"] == 202
    assert matched_b is call_bob


def test_missing_end_user_call_never_falls_back_to_other_end_user_call():
    from agentcc.models import AgentccToolCall
    from agentcc.services.mcp_approval_summary import args_fingerprint, call_view

    org = SimpleNamespace(id="org-1")
    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    identical_args = {"to": "ops@example.test", "action": "restart"}
    digest = args_fingerprint(identical_args)

    # Only Alice's call has arrived in Django; Bob's has not.
    call_alice = _make_call(
        pk=101,
        organization=org,
        arguments=identical_args,
        started_at=now - timedelta(seconds=10),
        evidence={"end_user": "end_user_alice"},
    )
    rec_bob = _make_approval_rec(
        approval_id="apr_bob_only",
        args_hash=digest,
        requested_at=now,
        expires_at=now + timedelta(minutes=10),
        end_user="end_user_bob",
    )

    fake_objects = SimpleNamespace(
        filter=lambda **kw: _FakeQuerySet([call_alice]).filter(**kw)
    )
    with patch.object(AgentccToolCall, "objects", fake_objects):
        view_b, rows_b, matched_b = call_view(org, rec_bob)

    assert matched_b is None
    assert rows_b == []
    assert view_b["approvable"] is False


def test_sealed_approval_id_digest_matching_isolates_calls():
    from agentcc.models import AgentccToolCall
    from agentcc.services.mcp_approval_summary import args_fingerprint, call_view

    org = SimpleNamespace(id="org-1")
    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    identical_args = {"channel": "#alerts", "text": "deploy"}
    digest = args_fingerprint(identical_args)

    sealed_a = "sealed_" + ("a" * 100)
    sealed_b = "sealed_" + ("b" * 100)

    call_a = _make_call(
        pk=301,
        organization=org,
        arguments=identical_args,
        started_at=now - timedelta(seconds=15),
        approval_id=sha256(sealed_a.encode()).hexdigest(),
    )
    call_b = _make_call(
        pk=302,
        organization=org,
        arguments=identical_args,
        started_at=now - timedelta(seconds=5),
        approval_id=sha256(sealed_b.encode()).hexdigest(),
    )

    rec_b = _make_approval_rec(
        approval_id=sealed_b,
        args_hash=digest,
        requested_at=now,
        expires_at=now + timedelta(minutes=10),
    )

    fake_objects = SimpleNamespace(
        filter=lambda **kw: _FakeQuerySet([call_a, call_b]).filter(**kw)
    )
    with patch.object(AgentccToolCall, "objects", fake_objects):
        view_b, _rows_b, matched_b = call_view(org, rec_b)

    assert view_b["approvable"] is True
    assert view_b["call_id"] == 302
    assert matched_b is call_b


def test_ingestion_evidence_preserves_end_user():
    from agentcc.services.mcp_tool_call_ingestion import _evidence

    ev = _evidence({"end_user": "cust_42", "account_label": "primary"})
    assert ev == {"end_user": "cust_42", "account_label": "primary"}
