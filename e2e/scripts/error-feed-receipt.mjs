// Only this projection leaves the runner. In particular, do not copy a result's
// errors, stdout, attachments or steps: the source fixtures carry actor evidence.
import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { listEntitledErrorFeedSpecs } from '../lib/shard.ts';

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
      cases.push({ id, listed: listing.length, status, duration_ms: duration });
    }
  }
  // Exact cardinality also rejects extra, unrecognised cases. Their titles and
  // any other free text in the reports are deliberately not copied to the receipt.
  parity &&= cases.length > 0 && new Set(cases.map(row => row.id)).size === cases.length
    && cases.length === discovered.length && cases.length === executed.length;
  return { cases, parity };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { ERROR_FEED_DIR: dir, RUNNER_TEMP, GITHUB_SHA: sha, GITHUB_RUN_ID: run_id,
    GITHUB_RUN_ATTEMPT: run_attempt } = process.env;
  const manifest = JSON.parse(readFileSync(new URL('../error-feed-cases.json', import.meta.url), 'utf8'));
  const readReport = name => {
    try { return JSON.parse(readFileSync(join(dir, name), 'utf8')); }
    catch { console.error(`Missing or unreadable ${name}`); return { suites: [], errors: [{}] }; }
  };
  const proof = reconcile(manifest, listEntitledErrorFeedSpecs(), readReport('listed.json'), readReport('ran.json'));
  const lines = (name, pattern) => {
    const records = readFileSync(join(dir, name), 'utf8').trim().split('\n');
    if (!records.every(line => pattern.test(line))) throw new Error(`Unexpected ${name} record`);
    return records;
  };
  const receipt = { sha, tree: execFileSync('git', ['rev-parse', 'HEAD^{tree}'], { encoding: 'utf8' }).trim(),
    run_id, run_attempt, images: lines('images', /^futureagi\/[a-z-]+:[0-9a-f]{40} sha256:[0-9a-f]{64} linux\/amd64$/),
    bootstrap: lines('bootstrap', /^[a-z-]+: exited 0$/), ...proof };
  writeFileSync(join(RUNNER_TEMP, 'error-feed-receipt.json'), JSON.stringify(receipt, null, 2) + '\n');
  console.log(`Error Feed: ${proof.cases.filter(row => row.status === 'passed').length}/${proof.cases.length} manifest cases passed.`);
  if (!proof.parity) { console.error('Error Feed case parity failed; see the case receipt.'); process.exitCode = 1; }
}
