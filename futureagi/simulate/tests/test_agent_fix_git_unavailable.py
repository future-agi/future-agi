import pytest

from simulate.services import agent_fix_engine
from simulate.services.agent_fix_engine import candidate_patch
from simulate.services.hosted_harness import HostedHarnessError


def test_candidate_patch_without_git_is_a_typed_501(monkeypatch):
    monkeypatch.setattr(agent_fix_engine.shutil, "which", lambda name: None)

    with pytest.raises(HostedHarnessError) as raised:
        candidate_patch({}, {"notes.txt": b"plain text\n"}, [])

    assert raised.value.code == "git_unavailable"
    assert raised.value.status_code == 501
    assert raised.value.retryable is False
