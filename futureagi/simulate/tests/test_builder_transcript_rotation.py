import json

import pytest

from simulate.models import HostedHarnessConversationTranscript
from simulate.services import hosted_harness_conversation as chat
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.tests.test_hosted_harness_conversation import _payload

KEY = {"project_key": "project", "provider_session_id": "session", "subpath": "thread"}


@pytest.fixture
def conversation(organization):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="rotate")
    return chat.ensure_conversation(job)


@pytest.mark.django_db
@pytest.mark.parametrize("bound", ["entries", "bytes"])
def test_resume_and_replay_across_segment_boundary(conversation, monkeypatch, bound):
    entries = [{"type": "text", "uuid": str(i), "value": "é"} for i in range(7)]
    byte_limit = len(
        json.dumps(entries[:2], separators=(",", ":"), ensure_ascii=False).encode()
    )
    if bound == "entries":
        monkeypatch.setattr(chat, "TRANSCRIPT_ENTRY_LIMIT", 2)
    else:
        monkeypatch.setattr(chat, "TRANSCRIPT_BYTES_LIMIT", byte_limit)
    append = chat.append_provider_transcript
    assert append(conversation, **KEY, entries=entries[:2]) == {"appended": 2}
    assert append(conversation, **KEY, entries=entries[1:]) == {"appended": 5}
    assert append(conversation, **KEY, entries=entries) == {"appended": 0}
    assert chat.load_provider_transcript(conversation, **KEY) == {
        "entries": entries,
        "subkeys": ["thread"],
    }
    rows = HostedHarnessConversationTranscript.no_workspace_objects.filter(
        conversation=conversation
    )
    assert sorted(len(batch) for batch in rows.values_list("entries", flat=True)) == [
        1,
        2,
        2,
        2,
    ]


@pytest.mark.django_db
def test_oversized_single_entry_returns_recovery_action_and_rolls_back(
    conversation, monkeypatch
):
    monkeypatch.setattr(chat, "TRANSCRIPT_BYTES_LIMIT", 60)
    with pytest.raises(HostedHarnessError) as exc:
        chat.append_provider_transcript(
            conversation,
            **KEY,
            entries=[{"type": "text"}, {"type": "text", "value": "x" * 60}],
        )
    assert exc.value.status_code == 413
    assert not exc.value.retryable
    assert "reduce" in exc.value.message.lower()
    assert chat.load_provider_transcript(conversation, **KEY)["entries"] is None
