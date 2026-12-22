FIXTURE_COMMIT = "a" * 40


def fixture_github_source(organization, workspace, suffix, *, refuse_at_launch=False):
    """A source isolated per seed, either locally readable or refused before checkout."""
    from simulate.services.code_archives import (
        store_commit_archive,
        stored_commit_archive,
    )
    from simulate.services.harness_versioning.archives import pack_archive

    source = {
        "kind": "github",
        "repository": f"e2e/agent-{suffix}",
        "ref": "e2e..invalid" if refuse_at_launch else "main",
        "visibility": "public",
    }
    if refuse_at_launch:
        return source
    source["commit_sha"] = FIXTURE_COMMIT
    identity = {
        "organization_id": organization.id,
        "workspace_id": workspace.id,
        "repository": source["repository"],
        "commit_sha": source["commit_sha"],
    }
    body = pack_archive({"source/agent.py": b"# Fixture agent\n"})
    stored = store_commit_archive(**identity, body=body)
    if not stored or stored_commit_archive(**identity) != body:
        raise RuntimeError("Environment seed could not store and read its source")
    return source
