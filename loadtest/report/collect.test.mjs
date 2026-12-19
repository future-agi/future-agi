import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  REPORT_SCHEMA, buildReport, checkTarget, diffReports, evaluate, firstSaturated, parseArgs,
  publicationSignals, summarizePublications,
} from './collect.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const PUB = JSON.parse(readFileSync(join(HERE, 'testdata/publication.json'), 'utf8'));
const pub = (patch = {}) => ({ ...structuredClone(PUB), ...patch });
const T0 = Date.parse('2026-12-15T10:00:00Z') / 1000;

/** A Prometheus query_range response; values are [offsetSeconds, "value"]. */
const matrix = (...series) => ({
  status: 'success',
  data: { resultType: 'matrix', result: series.map((values) => ({ metric: {}, values: values.map(([o, v]) => [T0 + o, v]) })) },
});

function fakeFetch(routes, calls = []) {
  return async (url, init) => {
    calls.push({ url: String(url), init });
    const query = new URL(url).searchParams.get('query');
    const hit = routes.find(([needle]) => query.includes(needle));
    if (!hit) return new Response(JSON.stringify(matrix()), { status: 200 });
    if (hit[1] === 500) return new Response('boom', { status: 500 });
    return new Response(JSON.stringify(hit[1]), { status: 200 });
  };
}

test('target guard: loopback or exact allow-host, never credentials in the URL', () => {
  assert.equal(checkTarget('http://127.0.0.1:9090').hostname, '127.0.0.1');
  assert.equal(checkTarget('http://localhost:9090').hostname, 'localhost');
  assert.equal(checkTarget('http://[::1]:9090').hostname, '[::1]');
  assert.throws(() => checkTarget('https://mimir.example'), /--allow-host/);
  assert.equal(checkTarget('https://Mimir.example/prometheus', ['mimir.example']).hostname, 'mimir.example');
  assert.throws(() => checkTarget('https://evil-mimir.example', ['mimir.example']), /--allow-host/);
  assert.throws(() => checkTarget('https://user:pw@127.0.0.1'), /userinfo/);
  assert.throws(() => checkTarget('http://127.0.0.1/?api_token=x'), /credential-like/);
  assert.throws(() => checkTarget('ftp://127.0.0.1'), /HTTP/);
  assert.throws(() => checkTarget('http://127.0.0.1/#x'), /fragments/);
});

test('publications: counters sum, percentiles keep the worst, one withheld headline withholds all', () => {
  const s = summarizePublications([pub(), pub({ run_id: '00000000000000a2',
    otlp_request_latency_from_scheduled_send: { p95_ms: 300, p99_ms: 100 },
    headline: { ...PUB.headline, status: 'withheld' } })]);
  assert.equal(s.publications, 2);
  assert.equal(s.attempted_spans, 9_000_000);
  assert.equal(s.requests, 1_800_000);
  assert.equal(s.request_outcomes.whole_request_rejected_with_retry_hint, 1800);
  assert.equal(s.otlp_request_p95_ms, 300);
  assert.equal(s.otlp_request_p99_ms, 260);
  assert.equal(s.offered_spans_per_second, 5000);
  assert.ok(Math.abs(s.acknowledged_spans_per_second - (2 * 4_495_000) / 1800) < 1e-9);
  assert.equal(s.headline, 'withheld');
  assert.deepEqual(s.collector_revisions, ['abc1234 (source: collector /healthz)']);
  assert.equal(s.ended_at, '2026-12-15T10:30:00.000Z');
  assert.equal(summarizePublications([]), null);
  assert.throws(() => summarizePublications([{ schema: 'fi.otlpbench.result.v1' }]), /not an otlpbench publication/);
});

test('publication signals: ratios over requests; missing spans only from a complete verification', () => {
  const v = publicationSignals(summarizePublications([pub()]));
  assert.equal(v.busy_rejection_ratio, 900 / 900_000);
  assert.equal(v.request_failure_ratio, 1000 / 900_000);
  assert.equal(v.acknowledged_missing_spans, 0);
  const incomplete = publicationSignals(summarizePublications([pub({ verification: { complete: false } })]));
  assert.equal(incomplete.acknowledged_missing_spans, null);
  assert.deepEqual(publicationSignals(null), {});
});

const COMPONENTS = [
  { id: 'redis', name: 'Redis', signals: [{ id: 'client_use', source: 'prometheus', threshold: 0.8, query: 'redis_q[{{window}}]' }] },
  { id: 'postgres', name: 'Postgres', signals: [{ id: 'connection_use', source: 'prometheus', threshold: 0.8, query: 'pg_q' }] },
  { id: 'collector', name: 'Collector', signals: [
    { id: 'otlp_request_p95_ms', source: 'publication', threshold: 50 },
    { id: 'auth', source: 'prometheus', threshold: null, query: 'auth_q' },
  ] },
  { id: 'gateway', name: 'Gateway', signals: [
    { id: 'in_flight_gate_shed_ratio', source: 'client', threshold: 0.001 },
    { id: 'busy', source: 'prometheus', threshold: 0, query: 'busy_q' },
  ] },
];

function promFor(routes, window = { rateWindow: 60 }) {
  const fetchImpl = fakeFetch(routes);
  return {
    window,
    prom: { run: async (query) => {
      const res = await fetchImpl(new URL(`http://127.0.0.1/api/v1/query_range?query=${encodeURIComponent(query)}`));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const body = await res.json();
      const points = body.data.result.flatMap((s) => s.values).map(([t, v]) => [t, v === '+Inf' ? Infinity : Number(v)]);
      return points.length ? points : null;
    } },
  };
}

test('evaluate: no data, failed queries, client sources and no Prometheus are "not measured", never zero', async () => {
  const pubValues = publicationSignals(summarizePublications([pub()]));
  const { prom, window } = promFor([['redis_q', matrix([[0, '0.5'], [60, '0.9'], [120, '0.95']])], ['busy_q', 500]]);
  const out = await evaluate(COMPONENTS, { pubValues, prom, window });
  const sig = (c, s) => out.find((x) => x.id === c).signals.find((x) => x.id === s);

  assert.deepEqual(
    { v: sig('redis', 'client_use').value, at: sig('redis', 'client_use').first_crossed_at },
    { v: 0.95, at: new Date((T0 + 60) * 1000).toISOString() },
  );
  assert.equal(sig('postgres', 'connection_use').measured, false);
  assert.equal(sig('postgres', 'connection_use').value, null);
  assert.equal(sig('postgres', 'connection_use').reason, 'no data for the run window');
  assert.match(sig('gateway', 'busy').reason, /query failed: HTTP 500/);
  assert.equal(sig('gateway', 'in_flight_gate_shed_ratio').reason, 'no load driver for this source yet');
  assert.equal(sig('collector', 'otlp_request_p95_ms').crossed, true);
  assert.equal(out.find((c) => c.id === 'postgres').status, 'not measured');
  assert.equal(out.find((c) => c.id === 'collector').status, 'partly measured');

  const none = await evaluate(COMPONENTS, { pubValues: {}, prom: null, window });
  assert.ok(none.every((c) => c.status === 'not measured'));
  assert.equal(none[0].signals[0].reason, 'no --prometheus URL');
  assert.equal(none[2].signals[0].reason, 'no otlpbench publication for this run');
});

test('evaluate: informational signals never saturate; +Inf is above the top bucket and crosses', async () => {
  const { prom, window } = promFor([['auth_q', matrix([[0, '50']])], ['busy_q', matrix([[0, 'NaN'], [30, '+Inf']])]]);
  const out = await evaluate(COMPONENTS, { pubValues: {}, prom, window });
  const auth = out[2].signals[1];
  assert.deepEqual([auth.measured, auth.value, auth.crossed], [true, 50, false]);
  const busy = out[3].signals[1];
  assert.deepEqual([busy.crossed, busy.value, busy.above_top_bucket], [true, null, true]);
});

test('first to saturate: the earliest timed crossing, then untimed crossings in file order', () => {
  const comp = (id, ...signals) => ({ id, signals });
  const s = (id, crossed, at = null) => ({ id, crossed, first_crossed_at: at, value: 1, threshold: 0 });
  assert.equal(firstSaturated([comp('a', s('x', false))]), null);
  assert.deepEqual(
    firstSaturated([
      comp('collector', s('p95', true)),
      comp('redis', s('mem', true, '2026-12-15T10:20:00.000Z')),
      comp('postgres', s('conn', true, '2026-12-15T10:05:00.000Z')),
    ]),
    { component: 'postgres', signal: 'conn', value: 1, threshold: 0, at: '2026-12-15T10:05:00.000Z' },
  );
  const untimed = [comp('collector', s('p95', true)), comp('gateway', s('busy', true))];
  assert.equal(firstSaturated(untimed).component, 'collector');
});

test('diff: only signals measured in both reports', () => {
  const report = (runId, ...rows) => ({ run_id: runId, generated_at: 'g',
    components: [{ id: 'redis', signals: rows.map(([id, measured, value]) => ({ id, measured, value })) }] });
  const d = diffReports(report('b', ['a', true, 0.9], ['b', true, 1], ['c', false, null]),
    report('a', ['a', true, 0.5], ['b', false, null], ['c', true, 2]));
  assert.equal(d.previous_run_id, 'a');
  assert.deepEqual(d.signals.map((x) => [x.signal, x.previous, x.current]), [['a', 0.5, 0.9]]);
  assert.ok(Math.abs(d.signals[0].change - 0.4) < 1e-9);
  assert.equal(diffReports(report('b'), null), null);
});

test('arguments: run ID and profile are validated before any path is built', () => {
  assert.throws(() => parseArgs(['--run-id', '../../etc', '--profile', 'smoke']), /run-id/);
  assert.throws(() => parseArgs(['--run-id', 'ABCDEF0123456789', '--profile', 'smoke']), /run-id/);
  assert.throws(() => parseArgs(['--run-id', '0123456789abcdef', '--profile', '../x']), /profile/);
  assert.throws(() => parseArgs(['--run-id']), /needs a value/);
  assert.throws(() => parseArgs(['--bogus', 'x']), /unknown flag/);
  assert.equal(parseArgs(['--run-id', '0123456789abcdef', '--profile', 'launch20k-req']).profile, 'launch20k-req');
});

test('build: range queries over the window with env credentials, no redirects, and a diff against the previous run', async () => {
  const root = mkdtempSync(join(tmpdir(), 'loadtest-report-'));
  const pubPath = join(root, 'pub.json');
  writeFileSync(pubPath, JSON.stringify(pub()));
  mkdirSync(join(root, '00000000000000b1'));
  writeFileSync(join(root, '00000000000000b1', 'report.json'), JSON.stringify({
    schema: REPORT_SCHEMA, run_id: '00000000000000b1', profile: 'launch20k-req', generated_at: '2026-12-14T00:00:00.000Z',
    components: [{ id: 'redis', signals: [{ id: 'client_use', measured: true, value: 0.4 }] }],
  }));
  mkdirSync(join(root, '00000000000000b2'));
  writeFileSync(join(root, '00000000000000b2', 'report.json'), JSON.stringify({
    schema: REPORT_SCHEMA, run_id: '00000000000000b2', profile: 'smoke', generated_at: '2026-12-15T00:00:00.000Z', components: [],
  }));
  const calls = [];
  const fetchImpl = fakeFetch([['redis_connected_clients', matrix([[0, '0.6']])]], calls);
  const args = parseArgs(['--run-id', '0123456789abcdef', '--profile', 'launch20k-req', '--publication', pubPath,
    '--prometheus', 'https://mimir.example/prometheus', '--allow-host', 'mimir.example', '--backend-image', 'img:1',
    '--results-root', root]);
  const r = await buildReport(args, { fetchImpl, env: { LOADTEST_PROM_AUTHORIZATION: 'Bearer t', LOADTEST_PROM_ORG_ID: 'stg' } });

  assert.equal(r.window.start, '2026-12-15T10:00:00.000Z');
  assert.equal(r.window.end, '2026-12-15T10:30:00.000Z');
  assert.equal(r.window.step, 15);
  assert.ok(calls.length > 5);
  const first = new URL(calls[0].url);
  assert.equal(first.pathname, '/prometheus/api/v1/query_range');
  assert.equal(first.searchParams.get('start'), String(T0));
  assert.equal(first.searchParams.get('step'), '15s');
  assert.ok(calls.every((c) => !new URL(c.url).searchParams.get('query').includes('{{window}}')));
  assert.ok(calls.some((c) => new URL(c.url).searchParams.get('query').includes('[60s]')));
  assert.deepEqual([calls[0].init.redirect, calls[0].init.headers.Authorization, calls[0].init.headers['X-Scope-OrgID']],
    ['error', 'Bearer t', 'stg']);
  assert.equal(r.revisions.backend_image, 'img:1');
  assert.deepEqual(r.diff.signals.map((d) => [d.component, d.signal, d.previous, d.current]), [['redis', 'client_use', 0.4, 0.6]]);
  assert.ok(r.not_measured.includes('gateway/in_flight_gate_shed_ratio'));
  assert.ok(r.not_measured.includes('postgres/connection_use'));

  await assert.rejects(buildReport(parseArgs(['--run-id', '0123456789abcdef', '--profile', 'x', '--publication', pubPath,
    '--prometheus', 'https://mimir.example']), { fetchImpl }), /--allow-host/);
  await assert.rejects(buildReport(parseArgs(['--run-id', '0123456789abcdef', '--profile', 'x']), { fetchImpl }), /run window is unknown/);
});

test('cli: writes report.json and report.md and refuses to overwrite them', () => {
  const root = mkdtempSync(join(tmpdir(), 'loadtest-cli-'));
  const argv = [join(HERE, 'collect.mjs'), '--run-id', '0123456789abcdef', '--profile', 'smoke',
    '--start', '2026-12-15T10:00:00Z', '--end', '2026-12-15T10:05:00Z', '--results-root', root];
  const out = execFileSync(process.execPath, argv, { encoding: 'utf8' });
  assert.match(out, /first to saturate: none/);
  const report = JSON.parse(readFileSync(join(root, '0123456789abcdef', 'report.json'), 'utf8'));
  assert.equal(report.schema, REPORT_SCHEMA);
  assert.equal(report.collector_load, null);
  assert.match(readFileSync(join(root, '0123456789abcdef', 'report.md'), 'utf8'), /not measured: no --prometheus URL/);
  const again = spawnSync(process.execPath, argv, { encoding: 'utf8' });
  assert.equal(again.status, 1);
  assert.match(again.stderr, /EEXIST/);
});
