"""The git helpers the agent-fix tests use say why git failed."""

import pytest

from simulate.tests._git_helpers import run_git
from simulate.tests.test_agent_fix_api import _git


def test_failure_message_carries_git_stderr(tmp_path):
    with pytest.raises(AssertionError) as caught:
        run_git(["rev-parse", "--verify", "no-such-ref"], tmp_path, text=True)

    message = str(caught.value)
    assert "rev-parse" in message
    assert "stderr: " in message
    assert message.split("stderr: ", 1)[1].strip()


def test_failure_message_decodes_bytes_stderr(tmp_path):
    with pytest.raises(AssertionError) as caught:
        run_git(["rev-parse", "--verify", "no-such-ref"], tmp_path)

    assert "b'" not in str(caught.value)


def test_git_helper_raises_with_stderr(tmp_path):
    with pytest.raises(AssertionError) as caught:
        _git(tmp_path, "clone", "-q", str(tmp_path / "missing"), str(tmp_path / "x"))

    message = str(caught.value)
    assert "clone" in message
    assert message.split("stderr: ", 1)[1].strip()


def test_git_helper_returns_stripped_stdout(tmp_path):
    assert _git(tmp_path, "--version").startswith("git version")
