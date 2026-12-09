"""Replays eval-task workflow histories recorded on temporalio 1.21.1 against the
current workflow code on the installed SDK. No server is needed: the Replayer
runs the workflow code against the recorded events and raises on any
nondeterminism or other replay failure.
"""

import json

import pytest
from replay_eval_tasks_harness import (
    ALL_PATCHES,
    HISTORIES_DIR,
    load_history,
    load_manifest,
    make_replayer,
    marker_patch_ids,
)
from temporalio.client import WorkflowHistory
from temporalio.workflow import NondeterminismError

MANIFEST = load_manifest()


def _ids():
    return [m["file"].removesuffix(".json") for m in MANIFEST]


def test_manifest_matches_files_on_disk():
    on_disk = {p.name for p in HISTORIES_DIR.glob("*.json")} - {"manifest.json"}
    assert on_disk == {m["file"] for m in MANIFEST}


@pytest.mark.parametrize("entry", MANIFEST, ids=_ids())
async def test_recorded_history_replays(entry):
    await make_replayer().replay_workflow(load_history(entry))


@pytest.mark.parametrize("patch_id", ALL_PATCHES)
def test_every_patch_site_has_a_post_and_pre_patch_history(patch_id):
    """Each patch id appears as a marker in a post-patch history, and a pre-patch
    history exists whose recording forced it off (no marker for it)."""
    post = [
        m
        for m in MANIFEST
        if m["path"] == "post-patch" and patch_id in m["patch_sites"]
    ]
    assert post, patch_id
    assert any(patch_id in marker_patch_ids(m) for m in post), (
        f"no history carries a marker for {patch_id}"
    )
    pre = [m for m in MANIFEST if patch_id in m["patches_disabled"]]
    assert pre, patch_id
    for m in pre:
        assert patch_id not in marker_patch_ids(m)


async def test_dropping_a_command_event_fails_replay():
    """The check bites: a history missing one scheduled activity is rejected."""
    entry = next(
        m
        for m in MANIFEST
        if m["file"].startswith("historical_drain_complete.current.run1")
    )
    hist = json.loads((HISTORIES_DIR / entry["file"]).read_text())
    events = hist["events"]
    # Remove the 3rd scheduled activity (and its start/complete events) so the
    # workflow's next command no longer matches the recorded one.
    sched = [
        i
        for i, e in enumerate(events)
        if e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED"
    ]
    victim = events[sched[2]]["eventId"]
    kept = [
        e
        for e in events
        if e["eventId"] != victim
        and e.get("activityTaskStartedEventAttributes", {}).get("scheduledEventId")
        != str(victim)
        and e.get("activityTaskCompletedEventAttributes", {}).get("scheduledEventId")
        != str(victim)
    ]
    hist["events"] = kept
    with pytest.raises(Exception, match="out of order|[Nn]ondetermin"):
        await make_replayer().replay_workflow(
            WorkflowHistory.from_json(entry["workflow_id"], hist)
        )


async def test_renaming_a_scheduled_activity_is_nondeterminism():
    entry = next(
        m
        for m in MANIFEST
        if m["file"].startswith("historical_drain_complete.current.run1")
    )
    raw = (HISTORIES_DIR / entry["file"]).read_text()
    assert raw.count('"claim_eval_batch_activity"') > 0
    broken = raw.replace(
        '"claim_eval_batch_activity"', '"claim_eval_batch_activity_renamed"'
    )
    with pytest.raises(NondeterminismError):
        await make_replayer().replay_workflow(
            WorkflowHistory.from_json(entry["workflow_id"], broken)
        )
