import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// An Agents-page code agent whose first version's reading timed out an hour ago, as a failed attempt leaves its
// runtime: preflight_status failed, preflighted_at at the old end, and a report holding the failed reading (with its
// call counts), the step, the error, the old sandbox's _diagnostics meta, and a source_scan the retry must keep.
// Made as lib/saved-agent-seed.ts makes its agent (connect_checked_source with no queued check, then the commit's
// code stored for the workspace), but inside the actor's workspace and left failed instead of passed.
const SEED_SCRIPT = `
import io
import json
import os
import tarfile
from datetime import timedelta

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import HarnessAgentVersionRuntime
from simulate.services.agent_connect import connect_checked_source
from simulate.services.code_archives import store_commit_archive


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    name = f"e2e-sim125-agent-{suffix}"
    repository = f"e2e-sim125/agent-{suffix}"
    commit_sha = "b" * 40
    connected = connect_checked_source(
        organization=organization,
        workspace=workspace,
        user=None,
        source={
            "kind": "github",
            "repository": repository,
            "ref": "main",
            "commit_sha": commit_sha,
            "visibility": "public",
        },
        name=name,
        queue_check=False,
        found_checked=True,
    )
    if not connected.created:
        raise SystemExit("retry read seed: the connect answered an agent that already stood for the source")
    version = connected.version
    code = b"print('agent')"
    entry = tarfile.TarInfo("source/agent.py")
    entry.size = len(code)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        tar.addfile(entry, io.BytesIO(code))
    if not store_commit_archive(
        organization_id=organization.id,
        workspace_id=workspace.id,
        repository=repository,
        commit_sha=commit_sha,
        body=archive.getvalue(),
    ):
        raise SystemExit("retry read seed: the commit's code could not be stored")
    old_end = timezone.now() - timedelta(minutes=62)
    old_start = old_end - timedelta(minutes=3)
    old_sandbox = f"sbx-sim125-old-{suffix}"
    updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version_id=version.id).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
        check_started_at=old_start,
        preflighted_at=old_end,
        preflight_report={
            "reading": {
                "status": "failed",
                "code": "agent_reading_timed_out",
                "message": "Reading timed out: gateway answered 504",
                "retryable": True,
                "details": {"calls": 6, "limit": 60},
            },
            "step": "reading",
            "error": "agent_reading_timed_out",
            "_diagnostics": {
                "sandbox_id": old_sandbox,
                "started_at": old_start.isoformat(),
                "finished_at": old_end.isoformat(),
            },
            "source_scan": {"detected_connectors": []},
        },
    )
    if updated != 1:
        raise SystemExit("retry read seed: the version has no runtime row")
    print(json.dumps({
        "agentDefinitionId": str(connected.definition.id),
        "agentVersionId": str(version.id),
        "agentName": name,
        "versionLabel": f"v{version.version_number}",
        "oldSandboxId": old_sandbox,
        "oldEnd": old_end.isoformat(),
    }))


main()
`;

export interface FailedReadingSeed {
  agentDefinitionId: string;
  agentVersionId: string;
  agentName: string;
  versionLabel: string;
  oldSandboxId: string;
  oldEnd: string;
}

export function seedFailedReadingVersion(opts: { organizationId: string; workspaceId: string }): FailedReadingSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-sim125-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `retry-read-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
    }) as FailedReadingSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
