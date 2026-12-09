import { createHash } from 'node:crypto';
import { test, expect } from '@playwright/test';
import {
  GRAPH_KINDS, KB_REFERENCE_PRODUCT_GAP, changedKinds, fingerprint, foreignKbAttempts, graphQueries,
  gridConfigAttempts, isExpectedRefusal, readGraph, redactAttempt, revokedTemplateAttempts,
  seedOwnFixtures, seedRevokedTemplate, type Attempt, type GraphScope, type Send,
} from '../lib/grid-graph';

// Offline: no stack, no database. A fake pg and a fake sender stand in for the harness.
const uuid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const scope: GraphScope = { organizationId: uuid(1), datasetId: uuid(2),
  templateIds: [uuid(3)], kbIds: [uuid(4)] };

test.describe('org-A graph reader (J03.L3, HR-JRN-12)', () => {
  test('covers every kind an L3 attempt can touch, with one labelled query each', () => {
    const queries = graphQueries(scope);
    expect(queries.map(q => q.kind)).toEqual([...GRAPH_KINDS]);
    for (const kind of ['dataset', 'row', 'column', 'cell', 'column_config', 'experiment',
      'experiment_dataset', 'experiment_prompt_config', 'experiment_agent_config', 'experiment_comparison',
      'experiment_eval_link', 'experiment_dataset_column_link', 'user_eval_metric', 'eval_template',
      'eval_template_version', 'knowledge_base', 'knowledge_base_file']) expect(GRAPH_KINDS).toContain(kind);
    expect(new Set(GRAPH_KINDS).size).toBe(GRAPH_KINDS.length);
  });

  test('every query is one parameterised, ordered, organisation-scoped SELECT', () => {
    for (const q of graphQueries(scope)) {
      expect(q.sql.trim(), q.kind).toMatch(/^SELECT /);
      expect(q.sql, q.kind).not.toContain(';');
      expect(q.sql, q.kind).not.toMatch(/\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|COPY|CALL)\b/i);
      expect(q.sql, q.kind).toMatch(/ORDER BY/);
      // Organisation id is always a bound parameter that the SQL references; no value is interpolated.
      expect(q.sql, q.kind).toContain(`$${q.params.indexOf(scope.organizationId) + 1}`);
      expect(q.sql, q.kind).not.toContain(scope.organizationId);
      expect(q.sql, q.kind).not.toContain(scope.datasetId);
      const used = [...q.sql.matchAll(/\$(\d+)/g)].map(m => Number(m[1]));
      expect(Math.max(...used), q.kind).toBe(q.params.length);
      expect(new Set(used).size, q.kind).toBe(q.params.length);
      expect(q.params, q.kind).toContainEqual(scope.organizationId);
    }
  });

  test('deleted rows are read: revocation and soft deletes must show up in the fingerprint', () => {
    for (const q of graphQueries(scope)) expect(q.sql, q.kind).not.toMatch(/NOT\s+\w+\.deleted/);
  });

  test('knowledge-base reads exclude asynchronous ingestion status and timestamps', () => {
    const kb = graphQueries(scope).find(q => q.kind === 'knowledge_base')!;
    expect(kb.sql).not.toMatch(/to_jsonb\(/);
    expect(kb.sql).not.toMatch(/\bstatus\b|updated_at|last_error/);
  });

  test('ids must be UUIDs and the scope must name an organisation and dataset', () => {
    expect(() => graphQueries({ ...scope, datasetId: "x'; DROP TABLE a;--" })).toThrow(/uuid/i);
    expect(() => graphQueries({ ...scope, templateIds: ['nope'] })).toThrow(/uuid/i);
    expect(() => graphQueries({ ...scope, organizationId: '' })).toThrow(/uuid/i);
    expect(() => graphQueries({ organizationId: scope.organizationId, datasetId: scope.datasetId })).not.toThrow();
  });

  test('fingerprints are labelled, stable, and a diff names only the changed kind', async () => {
    const store: Record<string, unknown[]> = {};
    const pg = async (sql: string, params: unknown[] = []) => {
      const q = graphQueries(scope).find(x => x.sql === sql)!;
      expect(params).toEqual(q.params);
      return (store[q.kind] ?? []) as Array<Record<string, unknown>>;
    };
    store.cell = [{ state: '{"v":"a"}' }];
    const before = await readGraph(pg, scope);
    expect(Object.keys(before)).toEqual([...GRAPH_KINDS]);
    for (const v of Object.values(before)) expect(v).toMatch(/^sha256:[0-9a-f]{64}$/);
    expect(await readGraph(pg, scope)).toEqual(before);
    expect(changedKinds(before, await readGraph(pg, scope))).toEqual([]);
    store.eval_template_version = [{ state: '{"deleted":true}' }];
    expect(changedKinds(before, await readGraph(pg, scope))).toEqual(['eval_template_version']);
    store.cell = [{ state: '{"v":"b"}' }];
    expect(changedKinds(before, await readGraph(pg, scope))).toEqual(['cell', 'eval_template_version']);
    expect(changedKinds({ cell: 'x' }, { cell: 'x', extra: 'y' })).toEqual(['extra']);
  });

  test('fingerprint matches the spec helper (sha256 of JSON.stringify)', () => {
    expect(fingerprint({ a: 1 })).toBe(`sha256:${createHash('sha256').update(JSON.stringify({ a: 1 })).digest('hex')}`);
    expect(fingerprint('a')).not.toBe(fingerprint('b'));
  });
});

type Call = { actor: string; method: string; path: string; data?: unknown };
function fakeSend(overrides: Record<string, { status: number; body: unknown }> = {}) {
  const calls: Call[] = [];
  const send: Send<string> = async (actor, method, path, data) => {
    calls.push({ actor, method, path, data });
    const key = `${method} ${path.replace(/[0-9a-f-]{36}/g, ':id')}`;
    if (overrides[key]) return overrides[key];
    if (path.endsWith('/eval-templates/create-v2/')) return { status: 200, body: { result: { id: uuid(30) } } };
    if (path.endsWith('/versions/create/')) return { status: 200, body: { result: { id: uuid(31), version_number: 2 } } };
    if (path.endsWith('/delete-eval-template/')) return { status: 200, body: { result: 'ok' } };
    if (path.endsWith('/create-dataset-manually/')) return { status: 200, body: { result: { dataset_id: uuid(32) } } };
    return { status: 500, body: {} };
  };
  return { calls, send };
}

test.describe('fixtures through public endpoints', () => {
  test('revoked template: A creates, versions and deletes; nothing is written directly', async () => {
    const { calls, send } = fakeSend();
    const fx = await seedRevokedTemplate(send, 'A', 'sfx');
    expect(fx).toMatchObject({ templateId: uuid(30), versionId: uuid(31) });
    expect(calls.map(c => `${c.actor} ${c.method} ${c.path.replace(uuid(30), ':t')}`)).toEqual([
      'A POST /model-hub/eval-templates/create-v2/',
      'A POST /model-hub/eval-templates/:t/versions/create/',
      'A POST /model-hub/delete-eval-template/',
    ]);
    expect(calls[2].data).toEqual({ eval_template_id: uuid(30) });
    expect((calls[0].data as { name: string }).name).toContain('e2e-');
    expect((calls[0].data as { model: string }).model).toBe('gpt-4o-mini');
  });

  test('a failed seed step stops and reports the step and status, never the body', async () => {
    const { send } = fakeSend({ 'POST /model-hub/delete-eval-template/': { status: 404, body: { secret: 'RAWVALUE' } } });
    const err = await seedRevokedTemplate(send, 'A', 'sfx').catch(e => e as Error);
    expect(String(err)).toContain('delete-eval-template');
    expect(String(err)).toContain('404');
    expect(String(err)).not.toContain('RAWVALUE');
  });

  test('B own fixtures: dataset and template via public paths, acting as B', async () => {
    const { calls, send } = fakeSend();
    const own = await seedOwnFixtures(send, 'B', 'sfx');
    expect(own).toEqual({ datasetId: uuid(32), templateId: uuid(30) });
    expect(calls.every(c => c.actor === 'B')).toBe(true);
    expect(calls.map(c => c.path)).toEqual(['/model-hub/develops/create-dataset-manually/',
      '/model-hub/eval-templates/create-v2/']);
  });

  const ids = { aTemplateId: uuid(30), aVersionId: uuid(31), aKbId: uuid(40), aDatasetId: uuid(41),
    aColumnId: uuid(42), bDatasetId: uuid(43), bTemplateId: uuid(44) };

  test('revoked-template and version-pin attempts carry the exact request and backend-derived refusals', () => {
    const attempts = revokedTemplateAttempts(ids);
    const byLabel = Object.fromEntries(attempts.map(a => [a.label, a]));
    const revoked = byLabel['B pins revoked A template and A version on B dataset'];
    expect(revoked).toMatchObject({ method: 'POST', path: `/model-hub/develops/${ids.bDatasetId}/add_user_eval/`, expected: [404] });
    expect(revoked.data).toMatchObject({ template_id: ids.aTemplateId, pinned_version_id: ids.aVersionId, run: false });
    const pin = byLabel['B pins A version on its own template'];
    expect(pin.expected).toEqual([400]);
    expect(pin.data).toMatchObject({ template_id: ids.bTemplateId, pinned_version_id: ids.aVersionId, run: false });
    const paths = attempts.map(a => `${a.method} ${a.path.replace(ids.aTemplateId, ':t').replace(ids.aVersionId, ':v')}`);
    expect(paths).toEqual(expect.arrayContaining([
      `POST /model-hub/eval-templates/:t/versions/create/`,
      `PUT /model-hub/eval-templates/:t/versions/:v/set-default/`,
      'POST /model-hub/delete-eval-template/',
    ]));
    for (const a of attempts) { expect(a.source, a.label).toMatch(/\.py:\d+/); expect(a.expected.length).toBeGreaterThan(0); }
    expect(attempts.every(a => a.data === undefined || JSON.stringify(a.data).includes('"run":true') === false)).toBe(true);
  });

  test('foreign KB attempts reference A KB from B own eval binding; gap probe is not a gate', () => {
    const attempts = foreignKbAttempts(ids);
    expect(attempts).toHaveLength(1);
    expect(attempts[0]).toMatchObject({ method: 'POST', path: `/model-hub/develops/${ids.bDatasetId}/add_user_eval/`, expected: [404] });
    expect(attempts[0].data).toMatchObject({ template_id: ids.bTemplateId, kb_id: ids.aKbId, run: false });
    expect(KB_REFERENCE_PRODUCT_GAP.accepts).toBe('POST /model-hub/eval-templates/create-v2/ knowledge_bases');
    expect(KB_REFERENCE_PRODUCT_GAP.evidence.join(' ')).toMatch(/separate_evals\.py:3099/);
    expect(JSON.stringify(attempts)).not.toContain('knowledge_bases');
  });

  test('grid/config attempts target A ids; experiment-id attempts exist only with an A experiment', () => {
    const base = gridConfigAttempts(ids);
    const paths = base.map(a => `${a.method} ${a.path}`);
    expect(paths).toEqual(expect.arrayContaining([
      `POST /model-hub/experiments/`,
      `PUT /model-hub/develops/${ids.aDatasetId}/update_column_type/${ids.aColumnId}/`,
      `DELETE /model-hub/develops/${ids.aDatasetId}/delete_column/${ids.aColumnId}/`,
      `POST /model-hub/develops/${ids.aDatasetId}/add_empty_columns/`,
      `GET /model-hub/column-config/${ids.aColumnId}/`,
    ]));
    const legacy = base.find(a => a.path === '/model-hub/experiments/')!;
    expect(legacy.data).toMatchObject({ dataset_id: ids.aDatasetId, column_id: ids.aColumnId });
    expect(legacy.expected).toEqual([400]);
    expect(base.find(a => a.path.includes('delete_column'))!.expected).toEqual([404]);
    expect(base.some(a => a.path.includes('/experiments/delete/'))).toBe(false);
    const withExp = gridConfigAttempts({ ...ids, aExperimentId: uuid(50) });
    const expPaths = withExp.filter(a => !base.includes(a) && !base.some(b => b.label === a.label)).map(a => `${a.method} ${a.path}`);
    expect(expPaths).toEqual(expect.arrayContaining([
      `POST /model-hub/experiments/${uuid(50)}/add-eval/`,
      'DELETE /model-hub/experiments/delete/',
      'POST /model-hub/experiments/re-run/',
    ]));
    expect(withExp.filter(a => a.path.includes('/experiments/delete/'))[0].expected).toEqual([404]);
  });

  test('refusal check and redaction: statuses are exact and no raw id is attached', () => {
    const [a] = revokedTemplateAttempts(ids);
    expect(isExpectedRefusal(a, a.expected[0])).toBe(true);
    expect(isExpectedRefusal(a, 200)).toBe(false);
    expect(isExpectedRefusal(a, null)).toBe(false);
    const all: Attempt[] = [...revokedTemplateAttempts(ids), ...foreignKbAttempts(ids), ...gridConfigAttempts({ ...ids, aExperimentId: uuid(50) })];
    const text = JSON.stringify(all.map(redactAttempt));
    for (const id of Object.values(ids).concat(uuid(50))) expect(text).not.toContain(id);
    expect(text).toContain(fingerprint(ids.aKbId).slice(0, 20));
    expect(redactAttempt(all[0])).toMatchObject({ method: all[0].method, expected: all[0].expected });
  });
});
