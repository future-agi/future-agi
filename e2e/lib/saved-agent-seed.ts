import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

/**
 * Seeds a code agent connected on the Agents page before agents kept a workspace: its
 * `AgentDefinition.workspace` is NULL, in the caller's organization, with one version that
 * passed its check, is in production, and a linked tracing project, so Build environment is
 * enabled on its page.
 *
 * A real connect reads the repository and checks the version in a sandbox, which this stack
 * does not start. So, as `lib/design-review-seed.ts` does, this runs the platform's own services
 * inside the backend container in the order a connect leaves them: `connect_checked_source`
 * with no workspace and no queued check (the agent and its first version), the check's pass on
 * the version's runtime, `make_production`, then the confirmed reading and the tracing project
 * on the agent. The source is a public GitHub repository pinned to a commit that does not
 * exist on GitHub, so `store_commit_archive` stores that commit's code for the actor's
 * workspace, as an earlier build there leaves it: the build reads it from storage instead of
 * cloning. A change to those services breaks this seeder loudly, at the call.
 */
export interface SavedAgentSeed {
  agentDefinitionId: string;
  agentVersionId: string;
  projectId: string;
  agentName: string;
}

const SEED_SCRIPT = `
import io
import json
import os
import tarfile
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.services.agent_connect import connect_checked_source
from simulate.services.code_archives import store_commit_archive
from simulate.services.harness_agent_versions import make_production
from tracer.models.project import Project


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    name = os.environ["SEED_NAME"]
    repository = f"e2e-agent9/agent-{suffix}"
    commit_sha = "a" * 40
    connected = connect_checked_source(
        organization=organization,
        workspace=None,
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
    )
    if not connected.created:
        raise SystemExit("saved agent seed: the connect answered an agent that already stood for the source")
    version = connected.version
    now = timezone.now()
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version_id=version.id).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED, preflighted_at=now,
    )
    make_production(version)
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
        raise SystemExit("saved agent seed: the commit's code could not be stored")
    project = Project.no_workspace_objects.create(
        name=f"e2e-agent9-project-{suffix}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    AgentDefinition.no_workspace_objects.filter(id=connected.definition.id).update(
        found_checked_at=now, production_project=project,
    )
    print(json.dumps({
        "agentDefinitionId": str(connected.definition.id),
        "agentVersionId": str(version.id),
        "projectId": str(project.id),
        "agentName": name,
    }))


main()
`;

export function seedSavedAgentWithoutWorkspace(opts: {
  organizationId: string;
  workspaceId: string;
  name: string;
}): SavedAgentSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-agent9-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `saved-agent-seed-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
      SEED_NAME: opts.name,
    }) as SavedAgentSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
