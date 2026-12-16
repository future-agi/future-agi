#!/usr/bin/env node
// Per-component load-test report: reads the run's otlpbench publications and,
// when given, a Prometheus-compatible API (read-only range queries) for the run
// window. Writes results/<run_id>/report.{json,md} and diffs against the
// previous report of the same profile. A source without data is "not
// measured", never zero.
import { readFileSync, readdirSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { isIP } from 'node:net';

export const REPORT_SCHEMA = 'fi.loadtest.report.v1';
const RUN_ID = /^[0-9a-f]{16}$/;
const PROFILE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const SUT_REVISION_FIELD = 'system-under-test revision or image digest';
const HERE = dirname(fileURLToPath(import.meta.url));

/** Same rule as otlpbench: loopback, or an exact --allow-host; no credentials in the URL. */
export function checkTarget(raw, allowHosts = []) {
  let u;
  try {
    u = new URL(raw);
  } catch {
    throw new Error(`invalid URL: ${raw}`);
  }
  if (!['http:', 'https:'].includes(u.protocol) || !u.hostname || u.username || u.password || u.hash) {
    throw new Error('endpoints must be HTTP(S), without userinfo or fragments; credentials belong in environment variables');
  }
  for (const key of u.searchParams.keys()) {
    if (/key|secret|token|password/i.test(key)) throw new Error('credential-like URL parameters are prohibited');
  }
  const host = u.hostname.replace(/^\[|\]$/g, '');
  if (isLoopback(host)) return u;
  if (!allowHosts.some((h) => h.toLowerCase() === host.toLowerCase())) {
    throw new Error(`non-loopback host ${host} needs an exact --allow-host`);
  }
  return u;
}

function isLoopback(host) {
  if (host.toLowerCase() === 'localhost') return true;
  if (isIP(host) === 4) return host.startsWith('127.');
  if (isIP(host) === 6) return host === '::1';
  return false;
}

/** Sums counters across publications; percentiles are never summed, the worst is kept. */
export function summarizePublications(pubs) {
  if (!pubs.length) return null;
  const sum = (f) => pubs.reduce((acc, p) => acc + (Number(f(p)) || 0), 0);
  const worst = (f) => {
    const values = pubs.map(f).filter((v) => Number.isFinite(v));
    return values.length ? Math.max(...values) : null;
  };
  for (const p of pubs) {
    if (typeof p.schema !== 'string' || !p.schema.startsWith('fi.otlpbench.publication.')) {
      throw new Error(`not an otlpbench publication: ${p.run_id ?? '(no run_id)'}`);
    }
  }
  const outcomeKeys = [
    'acknowledged',
    'partial_rejection',
    'whole_request_rejected_retryable',
    'whole_request_rejected_with_retry_hint',
    'whole_request_rejected_non_retryable',
    'ambiguous',
  ];
  const outcomes = Object.fromEntries(outcomeKeys.map((k) => [k, sum((p) => p.request_outcomes?.[k])]));
  const revisions = new Set();
  for (const p of pubs) {
    const d = (p.disclosures ?? []).find((x) => x.field === SUT_REVISION_FIELD);
    if (d && d.status !== 'not-captured' && d.value) revisions.add(d.value);
  }
  const allPublished = pubs.every((p) => p.headline?.status === 'published');
  return {
    publications: pubs.length,
    run_ids: pubs.map((p) => p.run_id),
    run_statuses: [...new Set(pubs.map((p) => p.run_status))],
    attempted_spans: sum((p) => p.counters?.attempted_spans),
    acknowledged_spans: sum((p) => p.counters?.acknowledged_spans),
    requests: sum((p) => p.counters?.requests),
    request_outcomes: outcomes,
    acknowledged_spans_per_second: sum((p) => {
      const window = p.headline?.load_window_seconds;
      return window > 0 ? p.counters?.acknowledged_spans / window : 0;
    }),
    offered_spans_per_second: sum((p) => p.headline?.offered_spans_per_second),
    // From the scheduled send: the actual-send figure omits collector stalls.
    otlp_request_p95_ms: worst((p) => p.otlp_request_latency_from_scheduled_send?.p95_ms),
    otlp_request_p99_ms: worst((p) => p.otlp_request_latency_from_scheduled_send?.p99_ms),
    acknowledged_missing_spans: sum((p) => p.verification?.missing_by_acknowledgement?.acknowledged_but_missing_spans),
    verification_complete: pubs.every((p) => p.verification?.complete === true),
    data_loss_detected: pubs.some((p) => p.verification?.data_loss_detected === true),
    headline: allPublished ? 'published' : 'withheld',
    collector_revisions: [...revisions],
    started_at: pubs.map((p) => p.started_at).sort()[0],
    ended_at: pubs
      .map((p) => new Date(Date.parse(p.started_at) + (p.headline?.load_window_seconds ?? 0) * 1000).toISOString())
      .sort()
      .at(-1),
  };
}

/** Values of the 'publication' signals, or an empty map without publications. */
export function publicationSignals(summary) {
  if (!summary) return {};
  const o = summary.request_outcomes;
  const total = o.acknowledged + o.partial_rejection + o.whole_request_rejected_retryable
    + o.whole_request_rejected_non_retryable + o.ambiguous;
  const ratio = (n) => (total > 0 ? n / total : null);
  return {
    otlp_request_p95_ms: summary.otlp_request_p95_ms,
    otlp_request_p99_ms: summary.otlp_request_p99_ms,
    busy_rejection_ratio: ratio(o.whole_request_rejected_with_retry_hint),
    request_failure_ratio: ratio(total - o.acknowledged),
    acknowledged_missing_spans: summary.verification_complete ? summary.acknowledged_missing_spans : null,
  };
}

/** One range query; returns [[unixSeconds, value]] as the max over series, or null when empty. */
export async function queryRange({ base, query, start, end, step, headers, fetchImpl = fetch }) {
  const url = new URL('api/v1/query_range', base.href.endsWith('/') ? base : new URL(`${base.href}/`));
  url.search = new URLSearchParams({ query, start: String(start), end: String(end), step: `${step}s` }).toString();
  const res = await fetchImpl(url, { headers, redirect: 'error', signal: AbortSignal.timeout(30_000) });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const body = await res.json();
  if (body.status !== 'success') throw new Error(body.error ?? 'query failed');
  const merged = new Map();
  for (const series of body.data?.result ?? []) {
    for (const [t, raw] of series.values ?? []) {
      const v = raw === '+Inf' ? Infinity : Number(raw);
      if (Number.isNaN(v)) continue;
      merged.set(t, Math.max(merged.get(t) ?? -Infinity, v));
    }
  }
  if (!merged.size) return null;
  return [...merged.entries()].sort((a, b) => a[0] - b[0]);
}

function crossing(points, threshold) {
  if (threshold === null || threshold === undefined) return null;
  const hit = points.find(([, v]) => v > threshold);
  return hit ? new Date(hit[0] * 1000).toISOString() : null;
}

/** Evaluates every signal; a missing source is 'not measured' with a reason. */
export async function evaluate(components, { pubValues, prom, window }) {
  const out = [];
  for (const c of components) {
    const signals = [];
    for (const s of c.signals) {
      const row = { id: s.id, source: s.source, unit: s.unit, threshold: s.threshold ?? null, value: null,
        measured: false, crossed: false, first_crossed_at: null, note: s.note ?? null };
      if (s.source === 'publication') {
        const v = pubValues[s.id];
        if (v === null || v === undefined) row.reason = 'no otlpbench publication for this run';
        else Object.assign(row, { value: v, measured: true, crossed: row.threshold !== null && v > row.threshold });
      } else if (s.source === 'prometheus') {
        if (!prom) row.reason = 'no --prometheus URL';
        else {
          try {
            const points = await prom.run(s.query.replaceAll('{{window}}', `${window.rateWindow}s`));
            if (!points) row.reason = 'no data for the run window';
            else {
              const peak = Math.max(...points.map(([, v]) => v).filter((v) => !Number.isNaN(v)));
              const at = crossing(points, row.threshold);
              Object.assign(row, { measured: true, crossed: at !== null, first_crossed_at: at,
                value: Number.isFinite(peak) ? peak : null, above_top_bucket: peak === Infinity || undefined });
            }
          } catch (err) {
            row.reason = `query failed: ${err.message}`;
          }
        }
      } else {
        row.reason = 'no load driver for this source yet';
      }
      signals.push(row);
    }
    const measured = signals.filter((s) => s.measured).length;
    out.push({ id: c.id, name: c.name, sources: c.sources,
      status: measured === 0 ? 'not measured' : measured === signals.length ? 'measured' : 'partly measured',
      saturated: signals.some((s) => s.crossed), signals });
  }
  return out;
}

/** The first component to cross a threshold: the earliest timed crossing, then untimed ones in file order. */
export function firstSaturated(components) {
  const earlier = (x, y) => {
    if ((x.at === null) !== (y.at === null)) return x.at !== null;
    if (x.at !== y.at) return x.at < y.at;
    return x.order < y.order;
  };
  let best = null;
  components.forEach((c, order) => {
    for (const s of c.signals) {
      if (!s.crossed) continue;
      const cand = { component: c.id, signal: s.id, value: s.value, threshold: s.threshold, at: s.first_crossed_at, order };
      if (!best || earlier(cand, best)) best = cand;
    }
  });
  if (!best) return null;
  const { order, ...rest } = best;
  return rest;
}

/** Signal-by-signal change against a previous report; only signals measured in both. */
export function diffReports(current, previous) {
  if (!previous) return null;
  const prev = new Map();
  for (const c of previous.components ?? []) for (const s of c.signals ?? []) {
    if (s.measured && s.value !== null) prev.set(`${c.id}/${s.id}`, s.value);
  }
  const rows = [];
  for (const c of current.components) for (const s of c.signals) {
    const key = `${c.id}/${s.id}`;
    if (!s.measured || s.value === null || !prev.has(key)) continue;
    rows.push({ component: c.id, signal: s.id, previous: prev.get(key), current: s.value, change: s.value - prev.get(key) });
  }
  return { previous_run_id: previous.run_id, previous_generated_at: previous.generated_at, signals: rows };
}

/** The latest report of the same profile under resultsRoot, other than runId. */
export function findPrevious(resultsRoot, profile, runId) {
  let entries;
  try {
    entries = readdirSync(resultsRoot, { withFileTypes: true });
  } catch {
    return null;
  }
  let best = null;
  for (const e of entries) {
    if (!e.isDirectory() || e.name === runId || !RUN_ID.test(e.name)) continue;
    try {
      const r = JSON.parse(readFileSync(join(resultsRoot, e.name, 'report.json'), 'utf8'));
      if (r.schema === REPORT_SCHEMA && r.profile === profile && (!best || r.generated_at > best.generated_at)) best = r;
    } catch {
      // No report in this run directory.
    }
  }
  return best;
}

const fmt = (v) => (v === null || v === undefined ? '-' : typeof v === 'number' ? String(Math.round(v * 1000) / 1000) : String(v));

export function renderMarkdown(r) {
  const lines = [`# Load test ${r.run_id} (${r.profile})`, '',
    `Window ${r.window.start} to ${r.window.end}. Backend image: ${r.revisions.backend_image ?? 'not recorded'}. `
    + `Collector: ${r.revisions.collector.length ? r.revisions.collector.join(', ') : 'not recorded'}.`, ''];
  const fs = r.first_saturated;
  lines.push(fs
    ? `**First to saturate:** ${fs.component} / ${fs.signal} = ${fmt(fs.value)} (threshold ${fmt(fs.threshold)})${fs.at ? ` at ${fs.at}` : ', time unknown'}.`
    : '**First to saturate:** none of the measured signals crossed a threshold.', '');
  if (r.collector_load) {
    const c = r.collector_load;
    lines.push('## Trace ingest (otlpbench)', '', '| Publications | Offered spans/s | Acknowledged spans/s | Requests | Worst p95 ms | Worst p99 ms | Headline | Data loss |',
      '|---|---|---|---|---|---|---|---|',
      `| ${c.publications} | ${fmt(c.offered_spans_per_second)} | ${fmt(c.acknowledged_spans_per_second)} | ${c.requests} | ${fmt(c.otlp_request_p95_ms)} | ${fmt(c.otlp_request_p99_ms)} | ${c.headline} | ${c.data_loss_detected ? 'yes' : 'no'} |`, '');
  }
  lines.push('## Components', '', '| Component | Signal | Value | Threshold | Crossed | Status |', '|---|---|---|---|---|---|');
  for (const c of r.components) for (const s of c.signals) {
    const status = s.measured ? (s.first_crossed_at ? `crossed at ${s.first_crossed_at}` : 'measured') : `not measured: ${s.reason}`;
    const value = s.above_top_bucket ? 'above top bucket' : fmt(s.value);
    lines.push(`| ${c.name} | ${s.id} | ${value} | ${fmt(s.threshold)} | ${s.crossed ? 'yes' : 'no'} | ${status} |`);
  }
  lines.push('');
  if (r.diff) {
    lines.push(`## Change since ${r.diff.previous_run_id}`, '', '| Component | Signal | Previous | Current | Change |', '|---|---|---|---|---|');
    for (const d of r.diff.signals) lines.push(`| ${d.component} | ${d.signal} | ${fmt(d.previous)} | ${fmt(d.current)} | ${fmt(d.change)} |`);
    lines.push('');
  }
  if (r.limitations.length) lines.push('## Limitations', '', ...r.limitations.map((l) => `- ${l}`), '');
  return lines.join('\n');
}

export function parseArgs(argv) {
  const a = { publications: [], allowHosts: [] };
  const take = (i) => {
    if (i + 1 >= argv.length) throw new Error(`${argv[i]} needs a value`);
    return argv[i + 1];
  };
  for (let i = 0; i < argv.length; i += 2) {
    const flag = argv[i];
    const v = take(i);
    switch (flag) {
      case '--run-id': a.runId = v; break;
      case '--profile': a.profile = v; break;
      case '--publication': a.publications.push(v); break;
      case '--prometheus': a.prometheus = v; break;
      case '--allow-host': a.allowHosts.push(v); break;
      case '--start': a.start = v; break;
      case '--end': a.end = v; break;
      case '--step': a.step = Number(v); break;
      case '--backend-image': a.backendImage = v; break;
      case '--results-root': a.resultsRoot = v; break;
      case '--components': a.components = v; break;
      default: throw new Error(`unknown flag ${flag}`);
    }
  }
  if (!RUN_ID.test(a.runId ?? '')) throw new Error('--run-id must be 16 lowercase hexadecimal characters');
  if (!PROFILE.test(a.profile ?? '')) throw new Error('--profile must be a lowercase profile name');
  return a;
}

export async function buildReport(args, { fetchImpl = fetch, env = process.env, now = new Date() } = {}) {
  const components = JSON.parse(readFileSync(args.components ?? join(HERE, 'components.json'), 'utf8')).components;
  const pubs = args.publications.map((p) => JSON.parse(readFileSync(p, 'utf8')));
  const summary = summarizePublications(pubs);
  const start = Date.parse(args.start ?? summary?.started_at ?? '');
  const end = Date.parse(args.end ?? summary?.ended_at ?? '');
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
    throw new Error('the run window is unknown: pass --start and --end, or at least one publication');
  }
  const seconds = (end - start) / 1000;
  const step = args.step > 0 ? args.step : Math.max(15, Math.ceil(seconds / 1000));
  const window = { start: new Date(start).toISOString(), end: new Date(end).toISOString(), step, rateWindow: Math.max(60, 4 * step) };
  let prom = null;
  if (args.prometheus) {
    const base = checkTarget(args.prometheus, args.allowHosts);
    const headers = {};
    if (env.LOADTEST_PROM_AUTHORIZATION) headers.Authorization = env.LOADTEST_PROM_AUTHORIZATION;
    if (env.LOADTEST_PROM_ORG_ID) headers['X-Scope-OrgID'] = env.LOADTEST_PROM_ORG_ID;
    prom = { run: (query) => queryRange({ base, query, start: start / 1000, end: end / 1000, step, headers, fetchImpl }) };
  }
  const evaluated = await evaluate(components, { pubValues: publicationSignals(summary), prom, window });
  const report = {
    schema: REPORT_SCHEMA,
    run_id: args.runId,
    profile: args.profile,
    generated_at: now.toISOString(),
    window,
    revisions: { backend_image: args.backendImage ?? null, collector: summary?.collector_revisions ?? [] },
    collector_load: summary,
    components: evaluated,
    first_saturated: firstSaturated(evaluated),
    not_measured: evaluated.flatMap((c) => c.signals.filter((s) => !s.measured).map((s) => `${c.id}/${s.id}`)),
    limitations: [
      'Percentiles across several otlpbench processes are the worst process, not a merged distribution.',
      'Prometheus values are the peak over the window at the query step; a spike shorter than the step can be missed.',
      ...(summary && summary.publications > 1 ? ['Keep-alive connections are reused: connection churn from many SDK clients is not measured.'] : []),
    ],
  };
  report.diff = diffReports(report, findPrevious(args.resultsRoot, args.profile, args.runId));
  return report;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  args.resultsRoot = resolve(args.resultsRoot ?? join(HERE, '..', 'results'));
  const report = await buildReport(args);
  const dir = join(args.resultsRoot, args.runId);
  mkdirSync(dir, { recursive: true });
  // 'wx' refuses to overwrite an earlier report of this run.
  writeFileSync(join(dir, 'report.json'), `${JSON.stringify(report, null, 2)}\n`, { flag: 'wx' });
  writeFileSync(join(dir, 'report.md'), renderMarkdown(report), { flag: 'wx' });
  const fs = report.first_saturated;
  console.log(`report ${join(dir, 'report.md')}; first to saturate: ${fs ? `${fs.component}/${fs.signal}` : 'none'}`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().catch((err) => {
    console.error(`collect: ${err.message}`);
    process.exit(1);
  });
}
