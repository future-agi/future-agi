import test from 'node:test';
import assert from 'node:assert/strict';
import { access, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { JOBS, getJob } from '../../benchmarks/context-hub/jobs.mjs';
import { createRegisteredDriver } from '../../benchmarks/context-hub/dispatcher.mjs';
import { main } from '../../benchmarks/context-hub/cli.mjs';
import { baselineReport, compareActionRuns, runJourney } from '../../benchmarks/context-hub/runner.mjs';
import { expectedLoadRows } from '../../benchmarks/context-hub/host-cohort.mjs';
import { digest } from '../../lib/skills-r3/canonical.mjs';
import { summarizeLedger } from '../../lib/skills-r3/ledger.mjs';
// Synthetic project id: the runner approves only the GCP project set in CTXHUB_GCP_PROJECT.
const gcpProject = 'synthetic-gcp-project';
process.env.CTXHUB_GCP_PROJECT = gcpProject;

// Registration and comparison mechanics only. Nothing here observes a real host, a hosted
// load row or a real comparator; product and competitor labels on synthetic runs only
// exercise the comparison rules.
const benchmarkRoot = new URL('../../benchmarks/context-hub/', import.meta.url);
const hash = 'a'.repeat(64);
const commit = 'b'.repeat(40);
const decision = { packet_sha256: hash, preconditions_sha256: hash };
const provenance = { product_base: commit, product_head: commit, product_tree: commit, sdk_commit: commit,
  fixture_hash: hash, runtime_digest: hash, package_hashes: [hash], lockfile_hashes: [hash], dirty: false,
  environment: 'gcp', project: gcpProject };
// Synthetic pins: the versions are placeholders for the mechanics, not supported host versions.
const hosts = Object.freeze([
  Object.freeze({ profile: 'claude-code', version: '1.0.0', runtime_sha256: 'c'.repeat(64) }),
  Object.freeze({ profile: 'codex', version: '0.167.1', runtime_sha256: 'd'.repeat(64) }),
]);
const job = getJob('J7');
const loadChecks = job.host_cohort.load_checks;
const otherValue = { identity: 'synthetic-approved', count: 1 };
const LOAD_EXPECTATIONS = 'Load expectations must require a matching row for every pinned host';

function cohortRegistration(cohort, overrides = {}) {
  return { job: 'J7', cohort, pinned_hosts: structuredClone(hosts), ...overrides };
}
function withoutKey(key) {
  const value = cohortRegistration('cold');
  delete value[key];
  return value;
}
const withHosts = (pinned) => cohortRegistration('cold', { pinned_hosts: pinned });
const codex = (overrides) => ({ ...hosts[1], ...overrides });

function fullRegistration(cohort, { rows = {}, ...overrides } = {}) {
  return { schema: 1, job: 'J7', cohort, evidence_scope: 'synthetic', customer_input_hash: hash,
    initial_conditions_hash: hash, safety_requirements_hash: hash, complete_job_boundary_hash: hash,
    population: job.population, fault_ids: job.fault_ids, pinned_hosts: structuredClone(hosts),
    expected_observations: Object.fromEntries(job.checks.map((check) => [check.id,
      rows[check.id] ?? (loadChecks.includes(check.id) ? expectedLoadRows(hosts) : otherValue)])),
    ...overrides };
}
function driverFor(observed = {}) {
  let faulted = false;
  return { mode: 'selftest', provenance,
    async perform(stage, { ledger }) {
      await ledger.measure({ dimension: 'A', primitive: stage.human_actions[0] ?? 'command', actor: 'synthetic-operator', step: stage.id,
        phase: stage.phase, target: 'synthetic-target', items: ['synthetic-item'], decision }, () => {});
      ledger.stage({ step: stage.id, phase: stage.phase, source: stage.id === 'verify-host-loads' ? 'clickhouse' : 'api', artifactHash: hash, decision });
      // The configured cohort skips cold stages, so faults belong to the first performed stage.
      if (!faulted) { faulted = true; for (const fault of job.fault_ids) ledger.fault(fault, `scenario-${fault}`); }
    },
    async observe(check) {
      const value = observed[check.id] ?? (loadChecks.includes(check.id) ? expectedLoadRows(hosts) : otherValue);
      return { source: check.sources[0], artifact_sha256: hash, value };
    },
    async teardown() { return { qualified: true }; },
  };
}
async function withDir(fn) {
  const root = await mkdtemp(join(tmpdir(), 'j7-registration-'));
  try { return await fn(root); } finally { await rm(root, { recursive: true, force: true }); }
}
const nullCounts = ['operator_actions', 'screen_transitions', 'handoffs', 'reconciliations', 'action_ratio', 'ten_x_actions'];
const unmeasuredCoverage = { status: 'not_measured', pinned_hosts: null, hosts_with_matching_load_row: null };

test('J7 declares a pinned host cohort whose load checks are registered checks, with no driver', async () => {
  assert.deepEqual(job.host_cohort, { profiles: ['claude-code', 'codex'], load_checks: ['pinned-host-load-rows', 'post-move-loads-match-lock'] });
  assert.equal(job.population.pinned_hosts, 2);
  assert.ok(job.population.pinned_hosts <= job.host_cohort.profiles.length);
  for (const id of loadChecks) assert.equal(job.checks.find((check) => check.id === id)?.kind, 'equal');
  assert.deepEqual(job.integration, { status: 'missing', module: null, flow_id: 'SKILLS-E2E-130', flow: 'install-turn.spec.ts', complete_job_qualified: false });
  await assert.rejects(access(new URL('drivers/j7.mjs', benchmarkRoot)), { code: 'ENOENT' });
  // Only host-load jobs carry the hook, so other registrations keep their shape.
  assert.deepEqual(JOBS.filter((candidate) => candidate.host_cohort).map(({ id }) => id), ['J7']);
});

test('dispatcher accepts well-formed J7 cold and configured cohorts and records only a not_measured report', async () => withDir(async (root) => {
  for (const cohort of ['cold', 'configured']) {
    const registration = cohortRegistration(cohort);
    assert.equal(await createRegisteredDriver({ jobId: 'J7', runId: 'j7-missing', registration }), null);
    const path = join(root, `${cohort}-input.json`);
    await writeFile(path, JSON.stringify(registration));
    const output = join(root, cohort);
    assert.equal(await main(['run', 'J7', 'j7-missing', path, 'registered', output]), 1);
    assert.deepEqual(await readdir(output), ['j7-missing.json'], 'no ledger is invented for an unavailable run');
    const report = JSON.parse(await readFile(join(output, 'j7-missing.json'), 'utf8'));
    assert.equal(report.status, 'not_measured');
    assert.equal(report.cohort, cohort);
    assert.equal(report.driver_status, 'missing');
    assert.equal(report.claim, 'Not qualified');
    for (const key of nullCounts) assert.equal(report[key], null);
    assert.deepEqual(report.verified_load_coverage, unmeasuredCoverage);
  }
}));

const malformed = [
  ['an unknown cohort', cohortRegistration('warm'), 'Pinned host registration must choose the cold or configured cohort'],
  ['a missing cohort', withoutKey('cohort'), 'Pinned host registration must choose the cold or configured cohort'],
  ['a differently cased cohort', cohortRegistration('Cold'), 'Pinned host registration must choose the cold or configured cohort'],
  ['another job', cohortRegistration('cold', { job: 'J6' }), 'Pinned host registration must name this job'],
  ['missing host pins', withoutKey('pinned_hosts'), 'Pin every host in the complete job'],
  ['no host pins', withHosts([]), 'Pin every host in the complete job'],
  ['one host pin', withHosts([hosts[0]]), 'Pin every host in the complete job'],
  ['three host pins', withHosts([...hosts, codex({ runtime_sha256: 'e'.repeat(64) })]), 'Pin every host in the complete job'],
  ['a duplicate profile', withHosts([codex({}), codex({ runtime_sha256: 'e'.repeat(64) })]), 'Pin each host profile once'],
  ['an unknown profile', withHosts([hosts[0], codex({ profile: 'cursor' })]), 'Pinned host profile is not supported'],
  ['a version range', withHosts([hosts[0], codex({ version: '^0.167.1' })]), 'Pin an exact host version'],
  ['a version tag', withHosts([hosts[0], codex({ version: 'latest' })]), 'Pin an exact host version'],
  ['a partial version', withHosts([hosts[0], codex({ version: '0.167' })]), 'Pin an exact host version'],
  ['a numeric version', withHosts([hosts[0], codex({ version: 167 })]), 'Pin an exact host version'],
  ['an uppercase runtime digest', withHosts([hosts[0], codex({ runtime_sha256: 'D'.repeat(64) })]), 'Pin the host runtime digest'],
  ['a short runtime digest', withHosts([hosts[0], codex({ runtime_sha256: 'd'.repeat(63) })]), 'Pin the host runtime digest'],
  ['an extra path key', withHosts([hosts[0], codex({ path: '/usr/local/bin/codex' })]), 'Pinned host entries carry only profile, version and runtime digest'],
  ['a missing runtime digest', withHosts([hosts[0], { profile: 'codex', version: '0.167.1' }]), 'Pinned host entries carry only profile, version and runtime digest'],
  ['a null host', withHosts([hosts[0], null]), 'Pinned host entries carry only profile, version and runtime digest'],
  ['a string host', withHosts([hosts[0], 'codex@0.167.1']), 'Pinned host entries carry only profile, version and runtime digest'],
];

test('dispatcher refuses each malformed J7 cohort for its own reason and the CLI writes nothing', async () => withDir(async (root) => {
  for (const [index, [label, registration, message]] of malformed.entries()) {
    // The exact message proves the host cohort check refused it, not an unknown job.
    await assert.rejects(createRegisteredDriver({ jobId: 'J7', runId: 'j7-malformed', registration }), { message }, label);
    const path = join(root, `input-${index}.json`);
    await writeFile(path, JSON.stringify(registration));
    const output = join(root, `output-${index}`);
    await assert.rejects(main(['run', 'J7', 'j7-malformed', path, 'registered', output]), Error, label);
    await assert.rejects(readdir(output), { code: 'ENOENT' }, label);
  }
}));

test('runner refuses J7 preregistrations whose load rows drop a host, expect a mismatch or change a pin', async () => withDir(async (root) => {
  const rows = expectedLoadRows(hosts);
  const cases = [
    ['a dropped host', { rows: { 'pinned-host-load-rows': rows.slice(0, 1) } }, LOAD_EXPECTATIONS],
    ['an expected lock mismatch', { rows: { 'pinned-host-load-rows': rows.map((row) => ({ ...row, matches_lock: false })) } }, LOAD_EXPECTATIONS],
    ['an unverified load', { rows: { 'post-move-loads-match-lock': rows.map((row, i) => (i ? { ...row, verified_load: false } : row)) } }, LOAD_EXPECTATIONS],
    ['a version other than the pin', { rows: { 'post-move-loads-match-lock': rows.map((row) => (row.profile === 'codex' ? { ...row, version: '0.167.0' } : row)) } }, LOAD_EXPECTATIONS],
    ['rows out of profile order', { rows: { 'pinned-host-load-rows': [...rows].reverse() } }, LOAD_EXPECTATIONS],
    ['no host pins', { pinned_hosts: undefined }, 'Pin every host in the complete job'],
  ];
  for (const [index, [label, overrides, message]] of cases.entries()) {
    const registration = fullRegistration('cold', overrides);
    if (registration.pinned_hosts === undefined) delete registration.pinned_hosts;
    const outputDir = join(root, `refused-${index}`);
    await assert.rejects(runJourney({ jobId: 'J7', runId: 'j7-refused', driver: driverFor(), registration, outputDir }), { message }, label);
    await assert.rejects(readdir(outputDir), { code: 'ENOENT' }, label);
  }
}));

test('a J7 run fails on the first load check that does not match a pinned host lock', async () => withDir(async (root) => {
  const rows = expectedLoadRows(hosts);
  const mismatched = rows.map((row) => (row.profile === 'codex' ? { ...row, matches_lock: false } : row));
  for (const [checkId, runId] of [['pinned-host-load-rows', 'j7-first-mismatch'], ['post-move-loads-match-lock', 'j7-post-move-mismatch']]) {
    const result = await runJourney({ jobId: 'J7', runId, driver: driverFor({ [checkId]: mismatched }), registration: fullRegistration('cold'), outputDir: root });
    assert.equal(result.status, 'failed');
    assert.equal(result.error_code, `oracle:${checkId}`);
    assert.equal(result.claim, 'Not qualified');
    assert.deepEqual(result.verified_load_coverage, { status: 'not_established', pinned_hosts: 2, hosts_with_matching_load_row: null });
    const persisted = JSON.parse(await readFile(join(root, `${runId}.json`), 'utf8'));
    assert.deepEqual(persisted.verified_load_coverage, result.verified_load_coverage);
    assert.ok(!JSON.stringify(result).includes('matches_lock'), 'observed rows are not echoed into the report');
  }
  // A missing row for one host also fails rather than counting the other host.
  const missing = await runJourney({ jobId: 'J7', runId: 'j7-missing-row', driver: driverFor({ 'pinned-host-load-rows': rows.slice(0, 1) }),
    registration: fullRegistration('configured'), outputDir: root });
  assert.equal(missing.error_code, 'oracle:pinned-host-load-rows');
  assert.equal(missing.verified_load_coverage.hosts_with_matching_load_row, null);
}));

test('configured J7 runs skip both cold stages; matched coverage is still a selftest with no claim or ratio', async () => withDir(async (root) => {
  const coldStages = job.steps.filter((stage) => stage.phase === 'cold').map((stage) => stage.id);
  assert.deepEqual(coldStages, ['install-pinned-hosts', 'sync-and-enable-loads']);
  for (const [cohort, count] of [['cold', 9], ['configured', 7]]) {
    const result = await runJourney({ jobId: 'J7', runId: `j7-${cohort}`, driver: driverFor(), registration: fullRegistration(cohort), outputDir: root });
    assert.equal(result.status, 'completed', cohort);
    assert.equal(result.stages.length, count);
    assert.equal(result.measurement.counts.A, count);
    assert.equal(result.stages.some((stage) => coldStages.includes(stage.id)), cohort === 'cold');
    assert.equal(result.claim, 'Not qualified');
    assert.deepEqual(result.verified_load_coverage, { status: 'matched_every_pinned_host', pinned_hosts: 2, hosts_with_matching_load_row: 2 });
    const review = { reviewer_id: 'independent', author_id: 'author', strongest_configured_route_hash: hash, receipt_sha256: hash };
    const comparison = compareActionRuns(result, { ...result, mode: 'competitor' }, review);
    assert.equal(comparison.status, 'not_measured');
    assert.equal(comparison.action_ratio, null);
    assert.equal(comparison.ten_x_actions, null);
  }
}));

test('J7 runs on different host pins are not comparators; identical pins still compare', async () => withDir(async (root) => {
  const customer = { evidence_scope: 'customer' };
  const run = (mode, runId, registration) => runJourney({ jobId: 'J7', runId, driver: { ...driverFor(), mode }, registration, outputDir: root });
  const review = (ours, other) => ({ reviewer_id: 'independent', author_id: 'author', strongest_configured_route_hash: hash, receipt_sha256: hash,
    ours_ledger_hash: summarizeLedger(ours.events).integrity.hash, competitor_ledger_hash: summarizeLedger(other.events).integrity.hash });
  // Same profiles and versions, so expected and observed load rows are unchanged; only one runtime digest differs.
  const repinned = [hosts[0], codex({ runtime_sha256: 'e'.repeat(64) })];
  const ours = await run('product', 'j7-pins-ours', fullRegistration('cold', customer));
  const same = await run('competitor', 'j7-pins-same', fullRegistration('cold', customer));
  const other = await run('competitor', 'j7-pins-other', fullRegistration('cold', { ...customer, pinned_hosts: structuredClone(repinned) }));
  for (const result of [ours, same, other]) assert.equal(result.status, 'completed', result.run_id);
  // The control pair reaches a measured comparison, so the refusal below is the pins rule.
  assert.equal(compareActionRuns(ours, same, review(ours, same)).status, 'measured_actions_only');
  assert.notEqual(ours.comparison_contract.pins, other.comparison_contract.pins);
  assert.deepEqual({ ...ours.comparison_contract, pins: null }, { ...other.comparison_contract, pins: null });
  const comparison = compareActionRuns(ours, other, review(ours, other));
  assert.equal(comparison.status, 'not_measured');
  assert.equal(comparison.reason, 'Runs on different host pins are not comparators');
  assert.equal(comparison.action_ratio, null);
  assert.equal(comparison.ten_x_actions, null);
  // Relabeling the report's pins cannot change the identity bound in the reviewed ledger.
  const relabeled = structuredClone(other);
  relabeled.comparison_contract.pins = ours.comparison_contract.pins;
  relabeled.comparison_identity = digest(relabeled.comparison_contract);
  const forged = compareActionRuns(ours, relabeled, review(ours, other));
  assert.equal(forged.status, 'not_measured');
  assert.equal(forged.reason, 'Missing, changed or invalid complete-job evidence');
}));

test('documented baselines and the qualification report list every registered job and claim no J7 measurement', async () => {
  const baselines = JSON.parse(await readFile(new URL('documented-baselines.json', benchmarkRoot), 'utf8'));
  const report = JSON.parse(await readFile(new URL('qualification-report.json', benchmarkRoot), 'utf8'));
  // The same mapping the documentation extractor produces from the job registry.
  const documentedJobs = JOBS.map((entry) => ({ job: entry.id, candidate_flow_refs: [...entry.audit_refs],
    best_applicable_measured_actions: null, strongest_configured_route: 'requires_independent_customer_workflow_review' }));
  assert.deepEqual(baselines.jobs, documentedJobs);
  assert.deepEqual(report.documented_baselines.jobs, documentedJobs);
  assert.deepEqual(baselines.flows.map((flow) => flow.ref), [...new Set(JOBS.flatMap((entry) => entry.audit_refs))]);
  for (const ref of job.audit_refs) assert.ok(baselines.flows.some((flow) => flow.ref === ref), ref);
  assert.equal(baselines.comparator_validation, 'not_conducted');
  assert.equal(report.documented_baselines.comparator_validation, 'not_conducted');

  assert.deepEqual(report.jobs, baselineReport(baselines).jobs);
  assert.deepEqual(report.jobs.map((entry) => entry.job), JOBS.map(({ id }) => id));
  for (const entry of report.jobs) {
    assert.equal(entry.status, 'not_measured', entry.job);
    assert.equal(entry.claim, 'Not qualified', entry.job);
    for (const key of nullCounts) assert.equal(entry[key], null, `${entry.job} ${key}`);
  }
  assert.deepEqual(report.jobs.find((entry) => entry.job === 'J7').verified_load_coverage, unmeasuredCoverage);
  assert.equal(report.general_10x_launch, 'not_established');
  assert.equal(report.human_study, 'not_conducted');
});
