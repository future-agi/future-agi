import { test, expect } from '../lib/fixtures';
import { AGENT_SOURCE_NAME, uploadAgentSource } from '../lib/agent-source';
import { E2E } from '../lib/env';
import { POLL } from '../lib/state-probe';

test.skip(process.env.E2E_STACK === 'standalone', 'mock-daytona and worker-reading run in the distributed E2E stack');

test('benchmark session routes stay scoped to the selected subset and sandbox', async ({ request }) => {
  const control = `${E2E.daytonaMockUrl}/api/sandbox`;
  const ids: string[] = [];
  try {
    // Leave both sandboxes alive: enabling the first must not enable the second.
    for (const tasks of [['bfcl-simple-1', 'bfcl-simple-kf'], ['bfcl-simple-2']]) {
      const created = await request.post(control, { data: { labels: { 'futureagi.job': 'subset-check' } } });
      expect(created.status()).toBe(200);
      const { id } = await created.json() as { id: string };
      ids.push(id);
      const toolbox = `${E2E.daytonaMockUrl}/toolbox/${id}`;
      const benchmark = { schema_version: 'futureagi.benchmark-job.v1', action: 'parity',
        benchmark_id: 'bfcl-v3-simple', upstream_revision: 'bfcl-v3.0', is_subset: true, selected_task_ids: tasks };
      const upload = await request.post(`${toolbox}/files/bulk-upload`, { multipart: {
        files: { name: '/work/job.json', mimeType: 'application/json',
          buffer: Buffer.from(JSON.stringify({ metadata: { benchmark_job: benchmark } })) },
      } });
      expect(upload.status()).toBe(200);
    }
    for (const [index, id] of ids.entries()) {
      const session = await request.post(`${E2E.daytonaMockUrl}/toolbox/${id}/process/session`, {
        data: { sessionId: 'alk-harness' },
      });
      expect(session.status()).toBe(index === 0 ? 200 : 404);
    }
  } finally {
    for (const id of ids) await request.delete(`${control}/${id}`);
  }
});

interface Scan {
  id: string;
  status: 'pending' | 'running' | 'found' | 'none' | 'error' | 'failed';
  agents: { name: string; entry: string; env_names: string[] }[];
  failure: { code: string; message: string } | null;
}
// simulate/models/agent_scan.py: the states a scan ends in other than found.
const SCAN_ENDED = ['none', 'error', 'failed'];

test('an uploaded folder is read through mock-daytona and its agent is found', async ({ actor, request }, testInfo) => {
  test.setTimeout(120_000);
  const source = await uploadAgentSource(request, actor);
  expect(source.name).toBe(AGENT_SOURCE_NAME);
  const started = await actor.api.post<{ id: string; status: string }>('/simulate/agents/scan/', {
    kind: 'archive', archive_artifact_id: source.source_id,
  });
  await testInfo.attach('seeded-scan', { contentType: 'application/json',
    body: JSON.stringify({ sourceId: source.source_id, scanId: started.id }) });

  let scan: Scan | undefined;
  await expect.poll(async () => {
    scan = await actor.api.get<Scan>(`/simulate/agents/scan/${started.id}/`);
    // An ended scan never reaches found: stop at once and name its failure.
    if (SCAN_ENDED.includes(scan.status)) {
      throw new Error(`scan ${started.id} ended ${scan.status}: ${scan.failure?.code || 'no failure code'}`);
    }
    return scan.status;
  }, POLL.ASYNC_JOB).toBe('found');

  expect(scan?.agents.map(({ name, entry, env_names }) => ({ name, entry, env_names })))
    .toEqual([{ name: 'support_agent', entry: 'main.py', env_names: ['ACME_API_KEY'] }]);

  const { calls } = await (await request.get(`${E2E.daytonaMockUrl}/calls`)).json() as { calls: string[] };
  expect(calls).toContain('POST /api/sandbox');
  expect(calls.some(call => /^DELETE \/api\/sandbox\/e2e-/.test(call))).toBe(true);
});
