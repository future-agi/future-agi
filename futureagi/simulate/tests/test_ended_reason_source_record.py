"""set_ended_reason records where a call's end reason came from."""

import hashlib
from types import SimpleNamespace

import pytest

from simulate.utils.ended_reason import (
    ENDED_REASON_SOURCE_KEY,
    EndedReasonSource,
    set_ended_reason,
)


def test_set_ended_reason_records_the_source_and_keeps_other_keys():
    call = SimpleNamespace(ended_reason=None, call_metadata={"keep": 1})
    fields = set_ended_reason(call, "Cancelled by user", EndedReasonSource.FIXED)
    digest = hashlib.sha256(b"Cancelled by user").hexdigest()[:16]
    assert fields == ["ended_reason", "call_metadata"]
    assert call.ended_reason == "Cancelled by user"
    assert call.call_metadata == {"keep": 1, ENDED_REASON_SOURCE_KEY: f"fixed:{digest}"}


def test_set_ended_reason_replaces_non_dict_metadata():
    call = SimpleNamespace(ended_reason=None, call_metadata=None)
    set_ended_reason(call, "", EndedReasonSource.PROVIDER)
    assert call.call_metadata == {ENDED_REASON_SOURCE_KEY: "provider:"}


def test_set_ended_reason_refuses_an_unknown_source():
    call = SimpleNamespace(ended_reason=None, call_metadata={})
    with pytest.raises(ValueError):
        set_ended_reason(call, "x", "request-body")
    assert call.ended_reason is None and call.call_metadata == {}
