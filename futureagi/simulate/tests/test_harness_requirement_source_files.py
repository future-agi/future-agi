"""Unit tests for attaching source file origins to credential requirements."""

from __future__ import annotations

from simulate.services.harness_provider import _attach_requirement_source_files


def test_attach_requirement_source_files_sets_deduplicated_paths() -> None:
    requirements = [
        {"environment_name": "DEV_TOKEN", "required": True, "status": "missing"},
        {"environment_name": "EXAMPLE_URL", "required": True, "status": "missing"},
        {"environment_name": "UNKNOWN_KEY", "required": False, "status": "missing"},
    ]
    env_reads = {
        "DEV_TOKEN": ((".env.dev", 2), (".env.dev", 9), ("agent/main.py", 14)),
        "EXAMPLE_URL": ((".env.example", 1),),
    }

    _attach_requirement_source_files(requirements, env_reads)

    assert requirements[0]["source_files"] == [".env.dev", "agent/main.py"]
    assert requirements[1]["source_files"] == [".env.example"]
    assert "source_files" not in requirements[2]
