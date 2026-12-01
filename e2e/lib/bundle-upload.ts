import { expect, type APIRequestContext } from '@playwright/test';
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { E2E } from './env';
import { knowledgeHeaders, type KnowledgeActor } from './kb-upload';
import { firstHopOptions } from './backend-transport';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

export interface BundleUpload { bundle_artifact_id: string; digest: string; generator_version: string }

/** Real multipart endpoints from simulate/views/harness_job.py. Synthetic bytes only. */
export async function uploadBundle(req: APIRequestContext, actor: KnowledgeActor,
  fixture: 'min' | 'forged' | 'other_version'): Promise<BundleUpload> {
  const url = `${E2E.apiUrl}/simulate/api/harness-jobs/bundles/`;
  const response = await req.post(url, firstHopOptions(url, E2E.apiUrl, {
    headers: knowledgeHeaders(actor),
    multipart: { file: { name: 'authoring.tgz', mimeType: 'application/gzip',
      buffer: readFileSync(new URL(`../fixtures/bundle_v2_${fixture}.tgz`, import.meta.url)) } },
  }));
  expect(response.status(), await response.text()).toBe(201);
  return response.json();
}

export async function uploadBundleAgent(req: APIRequestContext, actor: KnowledgeActor): Promise<string> {
  const form = new FormData();
  form.append('files', new Blob(['def answer(question):\n    return "hello"\n']), 'main.py');
  form.append('paths', 'main.py');
  form.append('name', 'bundle-fixture-agent');
  const url = `${E2E.apiUrl}/simulate/api/harness-jobs/sources/`;
  const response = await req.post(url, firstHopOptions(url, E2E.apiUrl, {
    headers: knowledgeHeaders(actor), multipart: form,
  }));
  expect(response.status(), await response.text()).toBe(201);
  return (await response.json()).source_id;
}

/** Like environment-seed.ts: use the real version writer for the UI fixture.
 * The mock only records dispatch; this does not certify a bundle or mark a job completed.
 * Without jobId this is a read-only inspection of the persisted sanitized upload.
 */
export function inspectBundleUpload(actor: KnowledgeActor, artifactId: string, jobId?: string) {
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-bundle-'));
  const script = join(dir, 'bundle.py');
  writeFileSync(script, `
import os, json
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from simulate.services.harness_bundle_upload import load_uploaded_bundle
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import record_authoring
from simulate.models import HostedHarnessJob
body = load_uploaded_bundle(os.environ["BUNDLE_ORG"], os.environ["BUNDLE_WORKSPACE"], os.environ["BUNDLE_ARTIFACT"])
files = archives.read_archive(body)
version_id = None
if os.environ["BUNDLE_JOB"]:
    job = HostedHarnessJob.no_workspace_objects.get(id=os.environ["BUNDLE_JOB"],
        organization_id=os.environ["BUNDLE_ORG"], workspace_id=os.environ["BUNDLE_WORKSPACE"])
    assert job.payload["source"]["bundle_artifact_id"] == os.environ["BUNDLE_ARTIFACT"]
    # The mock guest never reports, so mark the build done as environment-seed.ts does;
    # the workspace shows History only for a built environment.
    job.state = HostedHarnessJob.State.COMPLETED
    job.current_stage = "completed"
    job.save(update_fields=["state", "current_stage", "updated_at"])
    record_authoring(job, body, origin="authoring")
    job.refresh_from_db()
    version_id = str(job.environment_version_id)
print(json.dumps({"paths": sorted(files), "digest": json.loads(files["environment-bundle/manifest.json"])["digest"],
                  "environmentVersionId": version_id}))
`);
  try {
    return runSeedScript(resolveBackendContainer(), script, `bundle-${suffix}.py`, {
      BUNDLE_ORG: actor.organizationId, BUNDLE_WORKSPACE: actor.workspaceId,
      BUNDLE_ARTIFACT: artifactId, BUNDLE_JOB: jobId ?? '',
    }) as { paths: string[]; digest: string; environmentVersionId: string | null };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
