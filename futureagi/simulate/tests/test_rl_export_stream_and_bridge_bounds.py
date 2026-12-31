"""Regression tests for streaming RLDS export reads and source bridge bounds."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from simulate.services import alk_source_bridge, run_export


def test_read_call_rlds_steps_streams_chunks_without_calling_read():
    payload = (
        '{"step":1,"action":"open","note":"café"}\n'
        '\n{"step":2,"action":"finish","reward":1.0}\n'
    ).encode()

    class _StreamOnlyResponse:
        def __init__(self, data: bytes):
            self._data = data
            self.closed = False
            self.released = False

        def read(self, *_args, **_kwargs):
            raise AssertionError(
                "full .read() must not be called when .stream() exists"
            )

        def stream(self, amt: int = 65536):
            # Split mid-UTF-8 character ("é" = 0xc3 0xa9) across chunks.
            idx = self._data.index(b"\xc3\xa9") + 1
            yield self._data[:idx]
            yield self._data[idx:]

        def close(self):
            self.closed = True

        def release_conn(self):
            self.released = True

    resp = _StreamOnlyResponse(payload)
    fake_client = SimpleNamespace(get_object=lambda _b, _k: resp)
    call = SimpleNamespace(
        id=uuid4(),
        call_metadata={
            "alk_visual_artifacts": {
                "rlds_trajectory": {
                    "object_key": "harness-trial-media/org-1/job-1/call-1",
                    "format": "jsonl",
                    "schema_version": "alk.rlds-verl.v1",
                }
            }
        },
    )

    with patch.object(run_export, "get_storage_client", return_value=fake_client):
        steps, version = run_export._read_call_rlds_steps(call, organization_id="org-1")

    assert version == "alk.rlds-verl.v1"
    assert [s["step"] for s in steps] == [1, 2]
    assert steps[0]["note"] == "café"
    assert resp.closed is True
    assert resp.released is True


def test_read_call_rlds_steps_supports_iter_lines_without_read():
    class _IterLinesResponse:
        def __init__(self):
            self.closed = False
            self.released = False

        def read(self, *_args, **_kwargs):
            raise AssertionError(".read() must not be called when .iter_lines() exists")

        def iter_lines(self):
            yield b'{"step":1,"action":"click"}'
            yield b'{"step":2,"action":"submit","reward":0.5}'

        def close(self):
            self.closed = True

        def release_conn(self):
            self.released = True

    resp = _IterLinesResponse()
    fake_client = SimpleNamespace(get_object=lambda _b, _k: resp)
    call = SimpleNamespace(
        id=uuid4(),
        call_metadata={
            "alk_visual_artifacts": {
                "rlds_trajectory": {
                    "object_key": "alk-harness/org-1/job-1/call-2",
                    "format": "jsonl",
                }
            }
        },
    )

    with patch.object(run_export, "get_storage_client", return_value=fake_client):
        steps, _ = run_export._read_call_rlds_steps(call, organization_id="org-1")

    assert len(steps) == 2
    assert resp.closed is True
    assert resp.released is True


@pytest.mark.parametrize(
    "object_key",
    [
        "harness-trial-media/org-2/job-1/call-3",
        "alk-harness/org-2/job-1/call-3",
        "harness-trial-media/org-1/../org-2/job-1/call-3",
        "harness-authoring/org-1/job-1/call-3",
        "recordings/call-3.jsonl",
    ],
)
def test_an_export_reads_only_the_trajectories_kept_for_its_organization(object_key):
    reads: list[str] = []

    def get_object(_bucket, key):
        reads.append(key)
        raise AssertionError("not a trajectory of this organization")

    call = SimpleNamespace(
        id=uuid4(),
        call_metadata={
            "alk_visual_artifacts": {
                "timeline": {"steps": [{"step": 1, "action": {"type": "click"}}]},
                "rlds_trajectory": {"object_key": object_key, "format": "jsonl"},
            }
        },
    )

    with patch.object(
        run_export,
        "get_storage_client",
        return_value=SimpleNamespace(get_object=get_object),
    ):
        steps, _ = run_export._read_call_rlds_steps(call, organization_id="org-1")

    assert reads == []
    # The steps come from the call's own timeline instead.
    assert len(steps) == 1


def test_source_bridge_response_cap_is_bounded():
    assert 0 < alk_source_bridge.MAX_RESPONSE_BYTES <= 32 * 1024 * 1024
