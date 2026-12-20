"""Unit tests for restricting automated fix patches and PR trees to agent source paths."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.services.agent_fix_engine import candidate_patch, refuse_disallowed_paths
from simulate.services.agent_fix_github import _tree_entries
from simulate.services.hosted_harness import HostedHarnessError


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".GITHUB/Workflows/release.yml",
        "./.github/workflows/ci.yml",
        ".gitlab-ci.yml",
        "nested/.gitlab-ci.yml",
        ".circleci/config.yml",
        "Jenkinsfile",
        "JENKINSFILE",
        ".buildkite/pipeline.yml",
        ".azure-pipelines.yml",
        "azure-pipelines.yml",
        ".travis.yml",
        "src/../.github/workflows/ci.yml",
        "../outside.py",
    ],
)
def test_candidate_patch_refuses_ci_automation_and_traversal_paths(path):
    """Creating, modifying, or deleting CI configuration or traversal paths is refused."""
    base = {"src/agent.py": b"print('v1')\n"}
    proposed = {**base, path: b"name: ci\n"}
    with pytest.raises(HostedHarnessError) as exc_info:
        candidate_patch(base, proposed, [])
    assert exc_info.value.code == "fix_automation_path_changed"
    assert exc_info.value.status_code == 422


def test_candidate_patch_refuses_deleting_ci_configuration():
    """Deleting an existing CI configuration file is also refused."""
    base = {
        "src/agent.py": b"print('v1')\n",
        ".github/workflows/ci.yml": b"name: ci\n",
    }
    proposed = {"src/agent.py": b"print('v1')\n"}
    with pytest.raises(HostedHarnessError) as exc_info:
        candidate_patch(base, proposed, [])
    assert exc_info.value.code == "fix_automation_path_changed"


def test_candidate_patch_allows_normal_agent_source_when_ci_file_unchanged():
    """Unchanged CI configuration files in the base tree do not block normal agent edits."""
    base = {
        "src/agent.py": b"print('v1')\n",
        ".github/workflows/ci.yml": b"name: ci\n",
    }
    proposed = {
        "src/agent.py": b"print('v2')\n",
        ".github/workflows/ci.yml": b"name: ci\n",
    }
    patch_bytes = candidate_patch(base, proposed, [])
    assert b"src/agent.py" in patch_bytes
    assert b".github/workflows/ci.yml" not in patch_bytes


def test_candidate_patch_enforces_declared_agent_subfolder():
    """When an agent subfolder is configured, edits outside it are refused."""
    base = {
        "agents/support/prompt.py": b"PROMPT = 'v1'\n",
        "agents/other/prompt.py": b"PROMPT = 'other'\n",
    }
    allowed = {
        **base,
        "agents/support/prompt.py": b"PROMPT = 'v2'\n",
    }
    patch_bytes = candidate_patch(base, allowed, [], subfolder="agents/support")
    assert b"agents/support/prompt.py" in patch_bytes

    outside = {
        **base,
        "agents/other/prompt.py": b"PROMPT = 'changed'\n",
    }
    with pytest.raises(HostedHarnessError) as exc_info:
        candidate_patch(base, outside, [], subfolder="agents/support")
    assert exc_info.value.code == "fix_outside_agent_subfolder"
    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".gitlab-ci.yml",
        ".circleci/config.yml",
        "Jenkinsfile",
        "src/../.github/workflows/ci.yml",
    ],
)
def test_tree_entries_refuses_disallowed_paths_before_uploading_blobs(path):
    """_tree_entries rejects CI/automation paths before calling GitHub blob upload."""
    diff_output = f":000000 100644 {'0' * 40} {'a' * 40} A\0{path}\0".encode()

    def _local(*args):
        if args[0] == "diff-tree":
            return diff_output
        return b"content"

    with (
        patch("simulate.services.agent_fix_github._create") as create_mock,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _tree_entries("org/repo", _local, "abc123", "def456", "tok")

    assert exc_info.value.code == "fix_automation_path_changed"
    create_mock.assert_not_called()


def test_tree_entries_allows_normal_source_and_enforces_subfolder():
    """_tree_entries uploads normal source blobs and refuses paths outside subfolder."""
    diff_ok = (
        f":100644 100644 {'1' * 40} {'2' * 40} M\0agents/support/agent.py\0".encode()
    )

    def _local_ok(*args):
        if args[0] == "diff-tree":
            return diff_ok
        return b"print('ok')\n"

    with patch(
        "simulate.services.agent_fix_github._create", return_value={"sha": "blobsha"}
    ) as create_mock:
        entries = _tree_entries(
            "org/repo",
            _local_ok,
            "abc123",
            "def456",
            "tok",
            subfolder="agents/support",
        )
    assert entries == [
        {
            "path": "agents/support/agent.py",
            "mode": "100644",
            "type": "blob",
            "sha": "blobsha",
        }
    ]
    create_mock.assert_called_once()

    with (
        patch("simulate.services.agent_fix_github._create") as create_mock2,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _tree_entries(
            "org/repo",
            _local_ok,
            "abc123",
            "def456",
            "tok",
            subfolder="agents/other",
        )
    assert exc_info.value.code == "fix_outside_agent_subfolder"
    create_mock2.assert_not_called()


def test_refuse_disallowed_paths_handles_backslash_and_leading_dot_slash():
    """Normalized checks catch Windows-style separators and leading ./ prefixes."""
    with pytest.raises(HostedHarnessError) as exc_info:
        refuse_disallowed_paths([".\\.github\\workflows\\deploy.yml"])
    assert exc_info.value.code == "fix_automation_path_changed"
