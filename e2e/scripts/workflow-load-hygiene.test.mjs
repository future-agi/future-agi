import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { parse } from 'yaml';

const load = file => parse(readFileSync(new URL(`../../.github/workflows/${file}`, import.meta.url), 'utf8'));

// PR-only workflows: a newer push cancels the older first attempt. Reruns and
// every other event get their own run_id slot, so nothing else is cancelled.
const prOnly = [
  'worker-release-checks.yml',
  'ci-scope-pilot.yml',
  'devflow-approval-selftest.yml',
  'reviewer-assigner-selftest.yml',
  'base-digest-check.yml',
];
// Merge-path jobs: a missing cap falls back to 360 minutes, above the queue's
// 240-minute check timeout.
const mergePath = [
  ['frontend-develop.yml', 'quality-and-tests'],
  ['frontend-develop.yml', 'build-check'],
  ['api-contracts.yml', 'frontend-contracts'],
  ['api-contracts.yml', 'backend-contracts'],
  ['backend-queue-ci.yml', 'backend-tests'],
];
const coherence = ['frontend-develop.yml', 'frontend-main.yml'];

test('PR-only concurrency cancels only a first-attempt pull_request run', () => {
  for (const file of prOnly) {
    const { concurrency } = load(file);
    assert.equal(concurrency['cancel-in-progress'],
      "${{ github.event_name == 'pull_request' && github.run_attempt == '1' }}", file);
    assert.equal(concurrency.group,
      "${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && format('pr-{0}', github.event.pull_request.number) || github.run_id }}",
      file);
    assert.match(concurrency.group, /\|\| github\.run_id \}\}$/, file);
  }
});

test('merge-path jobs have a cap under the queue check timeout', () => {
  for (const [file, job] of mergePath) {
    const cap = load(file).jobs[job]['timeout-minutes'];
    assert.ok(Number.isInteger(cap) && cap >= 1 && cap <= 240, `${file} ${job}: ${cap}`);
  }
});

test('frontend caps stay coherent: more work never gets a smaller cap', () => {
  const develop = load('frontend-develop.yml').jobs;
  const main = load('frontend-main.yml').jobs;
  // Coverage is the slower superset of the plain suite.
  assert.ok(main['comprehensive-tests']['timeout-minutes'] > develop['quality-and-tests']['timeout-minutes']);
  // The same install and build.
  assert.equal(main['build-and-security']['timeout-minutes'], develop['build-check']['timeout-minutes']);
});

test('reviewer-assigner job ifs and crons name the same schedules', () => {
  const workflow = load('reviewer-assigner.yml');
  const crons = workflow.on.schedule.map(entry => entry.cron);
  const referenced = new Set();
  for (const [name, job] of Object.entries(workflow.jobs)) {
    for (const [, literal] of String(job.if ?? '').matchAll(/github\.event\.schedule == '([^']*)'/g)) {
      assert.ok(crons.includes(literal), `${name} compares an unscheduled cron: ${literal}`);
      referenced.add(literal);
    }
  }
  assert.ok(crons.length > 0);
  for (const cron of crons) assert.ok(referenced.has(cron), `no job runs on ${cron}`);
});

test('a change to any workflow read here starts this self-test', () => {
  const harness = load('e2e-harness-selftest.yml');
  const files = new Set([...prOnly, ...mergePath.map(([file]) => file), ...coherence, 'reviewer-assigner.yml']);
  for (const { paths } of [harness.on.pull_request, harness.on.push]) {
    for (const file of files) assert.ok(paths.includes(`.github/workflows/${file}`), file);
  }
});
