import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL, type StateProbe } from '../../lib/state-probe';
import { uploadBundle, uploadBundleAgent, inspectBundleUpload } from '../../lib/bundle-upload';

// Daytona is the distributed stack's test-only provider (docker-compose.e2e.yml).
test.skip(process.env.E2E_STACK === 'standalone', 'requires distributed mock-daytona and worker-reading');
const JOURNAL = 'http://127.0.0.1:28084/journal';
// simulate/views/harness_job.py and serializers/harness_job.py.
const JOBS = '/simulate/api/harness-jobs/';
const body = (source: string, bundle: string) => ({
  source: { kind: 'bundle', archive_artifact_id: source, bundle_artifact_id: bundle },
  agent: { connector: 'auto', config: {}, secret_refs: {} },
  scenario_count: 1, seed: 42, runtime: { max_duration_seconds: 600 },
  artifacts: { level: 'full', retention_days: 1, allow_bundle_download: true },
});
interface Journal { journal: { jobId: string | null; command: string }[] }
// Paths and JSON columns pinned from simulate/models/hosted_harness.py.
const JOB_SQL = `SELECT payload->'metadata'->>'provided_bundle' AS provided_bundle, bundle_digest
  FROM simulate_hosted_harness_job WHERE id = $1 AND organization_id = $2 AND workspace_id = $3`;
const UI_READY = 60_000;
// HostedHarnessJob.State: the states a job ends in. An ended job sends no further sandbox command.
// A job that completes between the journal read and this read has dispatched, so only
// the states a job reaches without its sandbox command stop the wait early.
const JOB_ENDED = ['failed', 'canceled'];
const JOB_STATE_SQL = `SELECT state, failure->>'code' AS code FROM simulate_hosted_harness_job WHERE id = $1`;

/** Stops a journal wait at once when the job has ended before its sandbox command, naming its failure. */
async function failIfEnded(probe: StateProbe, jobId: string): Promise<void> {
  const [job] = await probe.pg<{ state: string; code: string | null }>(JOB_STATE_SQL, [jobId]);
  if (job && JOB_ENDED.includes(job.state)) {
    throw new Error(`job ${jobId} ${job.state} before its sandbox command: ${job.code ?? 'no failure code'}`);
  }
}

// The mock does not execute ALK. These checks prove the real API/storage/gateway dispatch,
// and use the real version writer as a UI fixture (as lib/environment-seed.ts does).
// Real certification and completion remain a live-sandbox gate, not a mocked success.
test('SIM-E2E-094: a locally built bundle is dispatched without authoring and its version shows upload provenance', {
  tag: ['@flow'], annotation: flowAnnotation({
    id: 'SIM-E2E-094', area: 'simulate',
    userGoal: 'A developer submits a local authoring archive and sees its version provenance',
    steps: ['upload source and authoring archive', 'create a bundle job',
      'wait for the job-scoped sandbox command', 'mark the build done and snapshot the upload through record_authoring for the UI',
      'open environment History'],
    backendChecks: ['job records provided_bundle and the uploaded digest in the actor workspace',
      'journal dispatches certify before the hosted entrypoint, without bundle_author_v2',
      'versions API preserves source_kind and bundle_digest'],
    browserChecks: ['the uploaded environment version says Uploaded bundle with the local build time'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(240_000); // ASYNC_JOB + seed (60 s) + UI_READY + upload/headroom.
  const source = await uploadBundleAgent(page.request, actor);
  const bundle = await uploadBundle(page.request, actor, 'min');
  const created = await actor.api.request<{ job: { job_id: string } }>('post', JOBS, {
    data: body(source, bundle.bundle_artifact_id), headers: { 'Idempotency-Key': randomUUID() },
  });
  expect(created.status, JSON.stringify(created.body)).toBe(202);
  const jobId = created.body.job.job_id;
  await testInfo.attach('seeded', { contentType: 'application/json',
    body: JSON.stringify({ jobId, source, ...bundle, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
  try {
    const rows = await probe.pg<{ provided_bundle: string; bundle_digest: string }>(JOB_SQL,
      [jobId, actor.organizationId, actor.workspaceId]);
    expect(rows).toEqual([{ provided_bundle: 'true', bundle_digest: bundle.digest }]);
    let commands = '';
    await expect.poll(async () => {
      const response = await page.request.get(JOURNAL);
      expect(response.ok()).toBe(true);
      const journal = await response.json() as Journal;
      commands = journal.journal.filter((one) => one.jobId === jobId).map((one) => one.command).join('\n');
      const dispatched = commands.includes('fi.alk.harness.hosted_entrypoint');
      if (!dispatched) await failIfEnded(probe, jobId);
      return dispatched;
    }, POLL.ASYNC_JOB).toBe(true);
    expect(commands.includes('--certify-only')).toBe(true);
    expect(commands.includes('bundle_author_v2')).toBe(false);
    expect(commands.indexOf('--certify-only')).toBeLessThan(commands.indexOf('fi.alk.harness.hosted_entrypoint'));
    // Commands may contain ephemeral platform credentials; never attach them to reports.

    const snapshot = inspectBundleUpload(actor, bundle.bundle_artifact_id, jobId);
    expect(snapshot.digest).toBe(bundle.digest);
    const versions = await actor.api.get<{ environment: { id: string; source_kind: string; bundle_digest: string }[] }>(
      `/simulate/api/harness-environments/${jobId}/versions/`);
    expect(versions.environment).toEqual(expect.arrayContaining([expect.objectContaining({
      id: snapshot.environmentVersionId, source_kind: 'bundle', bundle_digest: bundle.digest,
    })]));
    await page.goto(`/dashboard/simulate/environments/${jobId}?tab=versions`);
    await expect(page.getByTestId(`history-entry-environment:${snapshot.environmentVersionId}`))
      .toContainText('Uploaded bundle (built locally at', { timeout: UI_READY });
  } finally {
    await actor.api.post(`${JOBS}${jobId}/cancel/`, { reason: 'user_canceled' });
  }
});

test('SIM-E2E-092: a forged runtime certificate is stripped and certification is dispatched again', {
  tag: ['@flow'], annotation: flowAnnotation({
    id: 'SIM-E2E-092', area: 'simulate',
    userGoal: 'A developer cannot bypass sandbox certification by uploading a forged certificate',
    steps: ['upload an authoring archive with forged certificates', 'inspect its stored bytes',
      'submit the bundle and wait for its sandbox command'],
    backendChecks: ['persisted upload has no runtime-validation.json at any depth and retains the bundle digest',
      'the job-scoped journal includes certificate removal and certify-only before execution'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000); // storage read (60 s), ASYNC_JOB, upload/headroom.
  const source = await uploadBundleAgent(page.request, actor);
  const bundle = await uploadBundle(page.request, actor, 'forged');
  const stored = inspectBundleUpload(actor, bundle.bundle_artifact_id);
  expect(stored.paths).toContain('environment-bundle/manifest.json');
  expect(stored.paths.filter((path) => path.split('/').at(-1) === 'runtime-validation.json')).toEqual([]);
  expect(stored.digest).toBe(bundle.digest);
  const created = await actor.api.request<{ job: { job_id: string } }>('post', JOBS, {
    data: body(source, bundle.bundle_artifact_id), headers: { 'Idempotency-Key': randomUUID() },
  });
  expect(created.status, JSON.stringify(created.body)).toBe(202);
  const jobId = created.body.job.job_id;
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ jobId, source, ...bundle, stored }) });
  try {
    let commands = '';
    await expect.poll(async () => {
      const response = await page.request.get(JOURNAL);
      expect(response.ok()).toBe(true);
      commands = ((await response.json()) as Journal).journal.filter((one) => one.jobId === jobId)
        .map((one) => one.command).join('\n');
      const dispatched = commands.includes('fi.alk.harness.hosted_entrypoint');
      if (!dispatched) await failIfEnded(probe, jobId);
      return dispatched;
    }, POLL.ASYNC_JOB).toBe(true);
    expect(commands.includes('--certify-only')).toBe(true);
    expect(commands.includes('rm -f /work/runtime-validation.json')).toBe(true);
    expect(commands.indexOf('rm -f /work/runtime-validation.json')).toBeLessThan(commands.indexOf('--certify-only'));
    expect(commands.includes('bundle_author_v2')).toBe(false);
    // Commands may contain ephemeral platform credentials; never attach them to reports.
  } finally {
    await actor.api.post(`${JOBS}${jobId}/cancel/`, { reason: 'user_canceled' });
  }
});

test('SIM-E2E-093: a bundle from an unsupported generator version asks for a fresh build', {
  tag: ['@flow'], annotation: flowAnnotation({
    id: 'SIM-E2E-093', area: 'simulate',
    userGoal: 'A developer gets an actionable mismatch instead of running an incompatible bundle',
    steps: ['upload source and an incompatible bundle', 'submit the bundle job'],
    backendChecks: ['API returns 409 bundle_version_mismatch with expected and got',
      'no job is created for the rejected upload in the actor workspace'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(120_000);
  const source = await uploadBundleAgent(page.request, actor);
  const bundle = await uploadBundle(page.request, actor, 'other_version');
  const created = await actor.api.request('post', JOBS, {
    data: body(source, bundle.bundle_artifact_id), headers: { 'Idempotency-Key': randomUUID() },
  });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ source, ...bundle, response: created }) });
  expect(created.status).toBe(409);
  expect(created.body).toMatchObject({ error: 'bundle_version_mismatch', expected: ['2'], got: 'e2e-incompatible' });
  const rows = await probe.pg(`SELECT id FROM simulate_hosted_harness_job
    WHERE organization_id = $1 AND workspace_id = $2 AND payload->'source'->>'bundle_artifact_id' = $3`,
  [actor.organizationId, actor.workspaceId, bundle.bundle_artifact_id]);
  expect(rows).toEqual([]);
});
