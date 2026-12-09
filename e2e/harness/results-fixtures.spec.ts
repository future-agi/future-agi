import { test, expect } from '@playwright/test';
import { createHash } from 'node:crypto';
import {
  ResultsSeedError, seedResultsFixtures, resultsAttempts, readResultsState, foreignOwnDatasetRefusals,
  type ResultsSend,
} from '../lib/results-fixtures';

// Offline: a scripted double of the public Results endpoints. No API, DB or browser is opened.
const uuid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
interface Call { method: string; path: string; data?: any; params?: any }

function double(opts: { failAt?: (c: Call) => number | undefined } = {}) {
  const calls: Call[] = [];
  let n = 100;
  const runs: Record<string, { evaluators: string[]; status: string; group?: string }> = {};
  let pin: string | null = null;
  const metrics: string[] = [];
  const send: ResultsSend = async <T>(method: string, fullPath: string, rawData?: unknown, params?: any) => {
    const data = rawData as any;
    const path = fullPath.split('?')[0];
    const call: Call = { method, path: fullPath, data, params };
    calls.push(call);
    const forced = opts.failAt?.(call);
    if (forced !== undefined) return { status: forced, body: { result: 'SECRET-BODY-VALUE' } as unknown as T };
    const ok = (status: number, result: unknown) => ({ status, body: { status: true, result } as unknown as T });
    if (method === 'POST' && /\/versions\/$/.test(path)) return ok(201, { id: uuid(1) });
    if (method === 'POST' && /\/external-metrics\/$/.test(path)) {
      const id = uuid(++n); metrics.push(id);
      return ok(200, { metric_id: id, evaluator_version_id: uuid(n + 1000), created: true });
    }
    if (method === 'POST' && path === '/model-hub/experiment-runs/') {
      runs[data.run_id] = { evaluators: data.evaluator_metric_ids, status: 'draft' };
      return ok(200, { id: data.run_id, status: 'draft' });
    }
    const ingest = /\/experiment-runs\/([^/]+)\/results\/$/.exec(path);
    if (ingest) { runs[ingest[1]].status = 'completed'; return ok(200, { run: { id: ingest[1], status: 'completed' }, items: [] }); }
    if (method === 'PUT' && /\/baseline\/$/.test(path)) { pin = data.run_id; return ok(200, { baseline_run_id: pin }); }
    if (method === 'GET' && /\/baseline\/$/.test(path)) return ok(200, { baseline_run_id: pin, label: pin && '#1', pinned_by: 'x', pinned_at: 't' });
    if (method === 'GET' && /\/runs\/$/.test(path)) {
      return ok(200, { count: Object.keys(runs).length, pinned_run_id: pin, baseline_run_id: pin, has_more: false,
        results: Object.entries(runs).map(([id, r]) => ({ run_id: id, status: r.status, dataset_version_id: uuid(1),
          comparison_group: createHash('sha256').update(r.evaluators.join()).digest('hex'), counts: { completed: 1 } })) });
    }
    if (method === 'GET' && /\/results\/$/.test(path)) return ok(200, { rows: [{ example_id: 'e', results: {} }], pagination: { page: 0 }, summary: {} });
    if (method === 'GET' && /\/results\/analysis\/$/.test(path)) return ok(200, { comparisons: [], availability: {} });
    throw new Error(`unscripted ${method} ${path}`);
  };
  return { send, calls };
}

test('seeder uses only public model-hub paths, in order, and returns typed ids', async () => {
  const d = double();
  const f = await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's1', randomUuid: (() => { let i = 500; return () => uuid(++i); })() });
  expect(d.calls.every(c => c.path.startsWith('/model-hub/'))).toBe(true);
  expect(d.calls.some(c => /chat|completion|proxy|playground|run-prompt/.test(c.path))).toBe(false);
  expect(d.calls[0]).toMatchObject({ method: 'POST', path: `/model-hub/datasets/${uuid(9)}/versions/` });
  expect(f.datasetId).toBe(uuid(9));
  expect(f.versionId).toBe(uuid(1));
  expect(f.baselineNone.runIds).toHaveLength(1);
  expect(f.pinned.runIds).toHaveLength(2);
  expect(f.pinned.baselineRunId).toBe(f.pinned.runIds[0]);
  expect(f.mixed.runIds).toHaveLength(2);
  expect(f.mixed.metricIds[0]).not.toBe(f.mixed.metricIds[1]);
  expect(f.mixed.evaluatorVersionIds[0]).not.toBe(f.mixed.evaluatorVersionIds[1]);
  expect(f.allRunIds.length).toBe(new Set(f.allRunIds).size);
  const pin = d.calls.find(c => c.method === 'PUT');
  expect(pin?.data).toEqual({ run_id: f.pinned.baselineRunId });
});

test('mixed runs pin different external metrics (same name, different source hash); both share version and plan', async () => {
  const d = double();
  await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's2', randomUuid: (() => { let i = 700; return () => uuid(++i); })() });
  const metrics = d.calls.filter(c => c.path.endsWith('/external-metrics/'));
  expect(metrics).toHaveLength(2);
  expect(metrics[0].data.name).toBe(metrics[1].data.name);
  expect(metrics[0].data.source_hash).not.toBe(metrics[1].data.source_hash);
  for (const m of metrics) expect(m.data.source_hash).toMatch(/^[0-9a-f]{64}$/);
  const runCalls = d.calls.filter(c => c.path === '/model-hub/experiment-runs/');
  const plans = new Set(runCalls.map(c => JSON.stringify([c.data.dataset_version_id, c.data.expected_items])));
  expect(plans.size).toBe(1);
  const withEval = runCalls.filter(c => c.data.evaluator_metric_ids.length > 0);
  expect(withEval).toHaveLength(2);
  expect(withEval[0].data.evaluator_metric_ids).not.toEqual(withEval[1].data.evaluator_metric_ids);
});

test('seeder fails closed with a status-only error that never echoes a response body', async () => {
  const d = double({ failAt: c => (c.method === 'PUT' ? 409 : undefined) });
  const err = await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's3' }).catch(e => e);
  expect(err).toBeInstanceOf(ResultsSeedError);
  expect(String(err.message)).toContain('409');
  expect(String(err.message)).not.toContain('SECRET-BODY-VALUE');
  const d2 = double({ failAt: c => (c.path.endsWith('/versions/') ? 500 : undefined) });
  await expect(seedResultsFixtures(d2.send, { datasetId: uuid(9), suffix: 's3' })).rejects.toThrow(/500/);
});

test('attempts cover baseline=none, pinned, implicit-pin and mixed on all three routes with backend-derived statuses', async () => {
  const d = double();
  const f = await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's4' });
  const attempts = resultsAttempts(f);
  const base = `/model-hub/datasets/${uuid(9)}/`;
  expect(attempts.every(a => a.method === 'GET' && a.path.startsWith(base))).toBe(true);
  const by = (name: string) => attempts.find(a => a.answer.name === name)!;
  const [n] = f.baselineNone.runIds;
  expect(by('results/ baseline=none').path).toBe(`${base}results/?runs=${n}&baseline=none`);
  expect(by('results/ baseline=none').answer).toMatchObject({ orgA: 200, orgB: 404, ownerOnly: true });
  expect(by('results/analysis/ baseline=none').path).toBe(`${base}results/analysis/?runs=${n}&baseline=none`);
  const [p, c] = f.pinned.runIds;
  expect(by('results/ pinned baseline').path).toBe(`${base}results/?runs=${p},${c}&baseline=${p}`);
  expect(by('results/ implicit pinned baseline').path).toBe(`${base}results/?runs=${p},${c}`);
  expect(by('results/analysis/ pinned baseline').path).toBe(`${base}results/analysis/?runs=${p},${c}&baseline=${p}`);
  const [m1, m2] = f.mixed.runIds;
  expect(by('results/ mixed evaluator versions').answer).toMatchObject({ orgA: 409, orgB: 404 });
  expect(by('results/ mixed evaluator versions').path).toBe(`${base}results/?runs=${m1},${m2}&baseline=none`);
  expect(by('results/analysis/ mixed evaluator versions').answer).toMatchObject({ orgA: 409, orgB: 404 });
  expect(by('runs/ pinned baseline').path).toBe(`${base}runs/?baseline=${p}`);
  expect(by('baseline/ read').path).toBe(`${base}baseline/`);
  for (const a of attempts) expect(a.source).toMatch(/\.py:\d+/);
});

test('own-dataset refusals send every A run through B dataset and expect 404, with absent values to scan for', async () => {
  const d = double();
  const f = await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's5' });
  const refusals = foreignOwnDatasetRefusals(f, uuid(77), 'e2e-input-text');
  const own = `/model-hub/datasets/${uuid(77)}/`;
  expect(refusals.length).toBeGreaterThanOrEqual(6);
  for (const r of refusals) {
    expect(r.path.startsWith(own)).toBe(true);
    expect(r.refusal.status).toBe(404);
    expect(Object.values(r.refusal.absent)).toContain(f.exampleId);
    expect(Object.values(r.refusal.absent)).toContain(f.versionId);
    expect(Object.values(r.refusal.absent)).toContain('e2e-input-text');
  }
  expect(refusals.some(r => r.path.includes(f.mixed.runIds[0]))).toBe(true);
});

test('state reader fingerprints runs, pin and result shape; changes on a pin or run change, never exposes raw ids', async () => {
  const d = double();
  const f = await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's6' });
  const a = await readResultsState(d.send, f);
  const b = await readResultsState(d.send, f);
  expect(a).toEqual(b);
  expect(a.runs).toMatch(/^sha256:[0-9a-f]{64}$/);
  expect(a.baseline).toMatch(/^sha256:[0-9a-f]{64}$/);
  expect(a.resultsShape).toMatch(/^sha256:[0-9a-f]{64}$/);
  expect(a.analysisShape).toMatch(/^sha256:[0-9a-f]{64}$/);
  expect(a.statuses).toEqual({ runs: 200, baseline: 200, results: 200, analysis: 200 });
  expect(a.combined).toMatch(/^sha256:/);
  expect(JSON.stringify(a)).not.toContain(f.pinned.runIds[0]);
  // pin moves -> baseline and combined change
  await d.send('PUT', `/model-hub/datasets/${uuid(9)}/baseline/`, { run_id: f.pinned.runIds[1] });
  const c = await readResultsState(d.send, f);
  expect(c.baseline).not.toBe(a.baseline);
  expect(c.combined).not.toBe(a.combined);
  expect(c.resultsShape).toBe(a.resultsShape);
});

test('state reader reads only: GET requests, and records a non-200 status instead of throwing', async () => {
  const d = double();
  const f = await seedResultsFixtures(d.send, { datasetId: uuid(9), suffix: 's7' });
  const before = d.calls.length;
  await readResultsState(d.send, f);
  const reads = d.calls.slice(before);
  expect(reads.length).toBeGreaterThanOrEqual(4);
  expect(reads.every(r => r.method === 'GET')).toBe(true);
  const failing = double({ failAt: c => (c.path.endsWith('/baseline/') && c.method === 'GET' ? 404 : undefined) });
  const g = await seedResultsFixtures(double().send, { datasetId: uuid(9), suffix: 's7' });
  const s = await readResultsState(failing.send, g);
  expect(s.statuses.baseline).toBe(404);
});
