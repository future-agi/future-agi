// Only this projection leaves the runner. In particular, do not copy a result's
// error messages, stdout, attachments or steps: the source fixtures carry actor evidence.
// For failed cases, only a sanitized spec file path, line/column, and closed-allowlist
// assertion matcher name are recorded so failures can be located without leaking values.
import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { errorFeedLegSpecs, listEntitledErrorFeedSpecs } from '../lib/shard.ts';

const SAFE_FAILURE_FILE = /^(?:flows|harness|lib|scripts)\/[a-zA-Z0-9._/-]+\.(?:spec\.ts|ts|mjs|js)$/;
const ALLOWED_MATCHERS = new Set([
  'toBe', 'toEqual', 'toStrictEqual', 'toHaveLength', 'toContain', 'toMatch',
  'toBeTruthy', 'toBeFalsy', 'toBeNull', 'toBeUndefined', 'toBeDefined',
  'toBeGreaterThan', 'toBeGreaterThanOrEqual', 'toBeLessThan', 'toBeLessThanOrEqual',
  'toBeVisible', 'toBeHidden', 'toBeEnabled', 'toBeDisabled', 'toHaveText',
  'toContainText', 'toHaveCount', 'toHaveValue', 'toHaveAttribute', 'toHaveURL',
  'toHaveTitle', 'toPass',
]);

function normalizeFailureFile(raw) {
  if (typeof raw !== 'string') return null;
  const normalized = raw.replaceAll('\\', '/');
  const marker = '/e2e/';
  const idx = normalized.lastIndexOf(marker);
  const rel = idx >= 0 ? normalized.slice(idx + marker.length) : normalized.replace(/^e2e\//, '');
  if (rel.includes('..') || !SAFE_FAILURE_FILE.test(rel)) return null;
  return rel;
}

function extractSafeMatcher(error) {
  if (!error || typeof error.message !== 'string') return null;
  const match = error.message.match(/expect\([^)]*\)\.(?:not\.)?(to[A-Za-z]+)/);
  if (match && ALLOWED_MATCHERS.has(match[1])) return match[1];
  if (/Test timeout of \d+ms exceeded/i.test(error.message)) return 'testTimeout';
  if (/Timeout \d+ms exceeded/i.test(error.message)) return 'timeout';
  return null;
}

export function sanitizedFailure(result) {
  const err = result?.error ?? (Array.isArray(result?.errors) ? result.errors[0] : null);
  if (!err || typeof err !== 'object') return null;
  const loc = err.location;
  const file = normalizeFailureFile(loc?.file);
  const line = Number.isSafeInteger(loc?.line) && loc.line > 0 ? loc.line : null;
  const column = Number.isSafeInteger(loc?.column) && loc.column > 0 ? loc.column : null;
  const matcher = extractSafeMatcher(err);
  if (!file && line === null && !matcher) return null;
  const out = {};
  if (file) out.file = file;
  if (line !== null) out.line = line;
  if (column !== null) out.column = column;
  if (matcher) out.matcher = matcher;
  return out;
}

function observations(report) {
  const rows = [];
  function visit(suite) {
    for (const spec of suite.specs ?? []) {
      const id = spec.title.split(':', 1)[0];
      for (const test of spec.tests) rows.push({ file: spec.file, id, pwId: spec.id, test });
    }
    for (const child of suite.suites ?? []) visit(child);
  }
  visit(report);
  return rows;
}

export function reconcile(manifest, entitledSpecs, listed, ran) {
  const discovered = observations(listed), executed = observations(ran);
  const cases = [];
  const files = Object.keys(manifest);
  let parity = !listed.errors?.length && !ran.errors?.length
    && files.length === entitledSpecs.length && entitledSpecs.every(file => Object.hasOwn(manifest, file));
  for (const [file, ids] of Object.entries(manifest)) {
    if (!Array.isArray(ids) || !ids.length) { parity = false; continue; }
    for (const id of ids) {
      const matches = row => row.file === file && row.id === id;
      const listing = discovered.filter(matches), actual = executed.filter(matches);
      const results = actual.flatMap(row => row.test.results);
      const result = results[0];
      const duration = Number.isSafeInteger(result?.duration) && result.duration >= 0 ? result.duration : null;
      const status = actual.length > 1 ? 'duplicate' : !result ? 'missing'
        : results.length !== 1 || result.retry !== 0 ? 'retried'
        : ['passed', 'failed', 'skipped', 'timedOut', 'interrupted'].includes(result.status) ? result.status : 'invalid';
      parity &&= listing.length === 1 && listing[0].test.expectedStatus === 'passed'
        && actual.length === 1 && actual[0].test.expectedStatus === 'passed'
        && !!listing[0].pwId && listing[0].pwId === actual[0].pwId && status === 'passed' && duration !== null;
      const failure = status !== 'passed' ? sanitizedFailure(result) : null;
      cases.push(failure
        ? { id, listed: listing.length, status, duration_ms: duration, failure }
        : { id, listed: listing.length, status, duration_ms: duration });
    }
  }
  // Exact cardinality also rejects extra, unrecognised cases. Their titles and
  // any other free text in the reports are deliberately not copied to the receipt.
  parity &&= cases.length > 0 && new Set(cases.map(row => row.id)).size === cases.length
    && cases.length === discovered.length && cases.length === executed.length;
  return { cases, parity };
}

// The whole manifest, before a leg checks its slice: it names exactly the
// entitled specs, every spec has cases, and no case ID appears twice. A leg
// alone cannot see a stale entry on another leg or an ID shared across legs.
export function wholeManifest(manifest, entitledSpecs) {
  const files = Object.keys(manifest).sort(), entitled = [...entitledSpecs].sort();
  const lists = Object.values(manifest), ids = lists.flat();
  return files.length > 0 && files.length === entitled.length && files.every((file, i) => file === entitled[i])
    && lists.every(list => Array.isArray(list) && list.length > 0)
    && ids.every(id => typeof id === 'string') && new Set(ids).size === ids.length;
}

// One leg's share of the manifest: the cases of the specs that leg runs.
// A leg spec the manifest does not name stays out, so reconcile's file count fails.
export function legManifest(manifest, legSpecs) {
  return Object.fromEntries(legSpecs.filter(file => Object.hasOwn(manifest, file)).map(file => [file, manifest[file]]));
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { ERROR_FEED_DIR: dir, RUNNER_TEMP, GITHUB_SHA: sha, GITHUB_RUN_ID: run_id,
    GITHUB_RUN_ATTEMPT: run_attempt } = process.env;
  const manifest = JSON.parse(readFileSync(new URL('../error-feed-cases.json', import.meta.url), 'utf8'));
  const readReport = name => {
    try { return JSON.parse(readFileSync(join(dir, name), 'utf8')); }
    catch { console.error(`Missing or unreadable ${name}`); return { suites: [], errors: [{}] }; }
  };
  // E2E_ERROR_FEED_LEG (k/N) is the same value playwright.config.ts used to pick this leg's specs.
  const leg = process.env.E2E_ERROR_FEED_LEG || '1/1', specs = errorFeedLegSpecs(leg);
  const proof = reconcile(legManifest(manifest, specs), specs, readReport('listed.json'), readReport('ran.json'));
  proof.parity &&= wholeManifest(manifest, listEntitledErrorFeedSpecs());
  const lines = (name, pattern) => {
    const records = readFileSync(join(dir, name), 'utf8').trim().split('\n');
    if (!records.every(line => pattern.test(line))) throw new Error(`Unexpected ${name} record`);
    return records;
  };
  const receipt = { sha, tree: execFileSync('git', ['rev-parse', 'HEAD^{tree}'], { encoding: 'utf8' }).trim(),
    run_id, run_attempt, leg, specs, images: lines('images', /^futureagi\/[a-z-]+:[0-9a-f]{40} sha256:[0-9a-f]{64} linux\/amd64$/),
    // The jobs that ran, and the Postgres mirror that keeps running (e2e-ci.yml).
    bootstrap: lines('bootstrap', /^(?:[a-z-]+: exited 0|trajectdb-pg-mirror: healthy)$/), ...proof };
  writeFileSync(join(RUNNER_TEMP, 'error-feed-receipt.json'), JSON.stringify(receipt, null, 2) + '\n');
  console.log(`Error Feed leg ${leg}: ${proof.cases.filter(row => row.status === 'passed').length}/${proof.cases.length} manifest cases passed.`);
  if (!proof.parity) { console.error('Error Feed case parity failed; see the case receipt.'); process.exitCode = 1; }
}
