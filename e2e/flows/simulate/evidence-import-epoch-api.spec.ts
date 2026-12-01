import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { endEvidenceBaseline, landEvidenceBatch, readEvidenceBaseline } from '../../lib/simulate-seed';

// API-level on purpose: the import review's screens land with the frontend PRs. This flow drives the
// same routes the review calls.
//
// Two stand-ins, because this stack starts no builder sandbox and no simulation runner
// (e2e/lib/evidence_epoch_seed.py, through the platform's own services):
// - the builder: landEvidenceBatch ends the drafting batch with one scenario saved per case, landed
//   through evidence_drafts.land as a finished turn's save lands, then forgets the batch. The stack's
//   sandbox start never returns, so it first ages that start's placeholder claim to its deadline
//   (time planted, not waited out), and forget clears it by its own rule;
// - the runner: endEvidenceBaseline fails the epoch's baseline run as one that could not be
//   scheduled (fail_unscheduled_run), and advance_issue_job ends the job, as its workflow does.
// The environment saves an agent version (seedEnvironment's agentVersion), which Epoch changes.
// Everything else is the product: create, draft, Stop, the review, Run Epoch and its refusals.
// On this stack the baseline cannot pass (no sandbox: the gateway workflow fails it
// hosted_launch_failed), so this flow covers Run Epoch again after an Epoch that ended by its
// baseline failing. Coverage it does not claim, pinned in pytest instead, all in
// simulate/tests/test_evidence_run_epoch.py: Run Epoch again after a COMPLETED Epoch
// (test_run_epoch_again_after_a_completed_epoch_reruns_its_kept_cases), a second Epoch from a kept
// repeat (test_a_kept_repeat_runs_again_in_a_second_epoch_after_a_completed_one), a kept scenario
// removed from the suite (test_a_kept_scenario_removed_from_the_suite_is_refused_in_product_words);
// and the cap on sources (test_evidence_review_api.py).
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. import six transcripts: the import holds 18 cases.
// 2. draft only the seven sources (case_ids of variant 0, not all_pending): one batch of seven.
// 3. skip the Stop call: the review is not stopped.
// 4. seed the environment without agentVersion: the review's blocker is environment_agent_unversioned.
// 5. keep two drafted cases: Run Epoch refuses too few scenarios.
// 6. compare the baseline's scenarios with the first three drafted cases' keys plus one more: they differ.
// 7. read the dispatch of a run id that was never dispatched (the import's environment): no workflow.
// 8. compare the review's baseline with another test execution id: the link differs.
// 9. end the baseline before the repeat: the repeat starts a second job instead of being refused.
// 10. skip the runner stand-in: the review's epoch still measures.
// 11. (product side) the backend without TH-11442 (no kept cases): Run Epoch again is refused
//     evidence_nothing_to_run and no second job is made.
// 12. compare the second baseline's scenarios with the kept keys plus one more: they differ.

// Routes, pinned from simulate/views/harness_environment.py.
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;
const route = (env: string, id: string, tail: string) => `${imports(env)}${id}/${tail}`;
// Copy, pinned from simulate/services/agent_fix_issue.py (_next_step: the import's kept cases still run).
const NEXT_STEP = 'Run Epoch again.';
// simulate/selectors/agent_fix.py fewest_failing_cases(): ceil(AGENT_FIX_MIN_FAILING_CASES 12 / 4).
const FEWEST_SCENARIOS = 3;

// EvidenceImportReviewSerializer, the fields this flow reads.
interface Review {
  id: string;
  drafting: boolean;
  progress: {
    total: number; pending: number; queued: number; drafting: number; drafted: number;
    batch_size: number; batches_done: number; batches_total: number; stopped: boolean; stopped_reason: string | null;
  };
  epoch_blocker: { code: string; message: string } | null;
  epoch: {
    state: string; job_id: string; baseline_run_id: string | null; baseline_run_test_id: string | null;
    ending: { code: string; message: string } | null;
  } | null;
  cases: { id: string; status: string; variant: number }[];
}

async function refused(sent: Promise<unknown>): Promise<{ status: number; error: string; message: string }> {
  try {
    await sent;
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    const body = failure.body as { error: string; message: string };
    return { status: failure.status, error: body.error, message: body.message };
  }
  throw new Error('expected the request to be refused');
}

test(
  'SIM-E2E-054: a person drafts an import in batches, stops it, runs an Epoch from its review and runs it again on the kept cases once it ends',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-054',
      area: 'simulate',
      userGoal:
        'A person imports seven transcripts as variants, drafts them in batches, stops drafting, runs an Epoch from the import\'s review, is refused a second one while it is open, and once it ends runs Epoch again on the same kept cases',
      steps: [
        'seed a built, versioned environment whose agent has a saved version (lib/environment-seed.ts)',
        'import seven transcripts with the variants goal',
        'draft every waiting case',
        'stop drafting',
        'the builder stand-in lands the batch drafting now',
        'read the review',
        'run Epoch from the review, keeping three drafted cases',
        'run Epoch again',
        'the runner stand-in ends the baseline',
        'read the review and run Epoch again with the same kept cases',
      ],
      backendChecks: [
        'the import holds 21 cases, seven sources and two variants of each, in simulate_evidence_import_case',
        'drafting counts cases, variants included: one batch drafts 20 and one case waits, two batches in all',
        'Stop answers stopped with reason user; the batch in flight keeps its 20 cases and the waiting one is pending again',
        'once the batch lands the review shows 20 drafted cases, one pending, nothing drafting, and no epoch blocker',
        'Run Epoch answers a measuring epoch, one simulate_agent_fix_issue_job row links the import, the three kept cases are added and the other 18 discarded',
        "the epoch's baseline is a new run of the environment frozen with exactly the kept cases' scenarios (simulate_hosted_harness_job)",
        "the baseline run is dispatched: its gateway workflow hosted-harness-<run id> exists in Temporal, read in the backend",
        "the job's baseline is that run, and the review's epoch shows its test execution and run test",
        'a second Run Epoch while that job is open is refused with evidence_import_in_epoch, and no second job is made',
        'once the baseline fails the review shows the epoch ended with issue_epoch_baseline_failed and "Run Epoch again.", and no epoch blocker',
        'Run Epoch again with the same kept cases starts: a measuring epoch of a second job (two simulate_agent_fix_issue_job rows), and a new baseline run frozen with exactly the kept cases\' scenarios',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // Environment seed (~30 s), the builder stand-in (up to 150 s while the forget activity settles the batch),
    // the runner stand-in (~10 s) and a dozen API calls.
    test.setTimeout(360_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(16)}`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim52-env-${suffix}`,
      agentVersion: true,
    });
    const env = environment.environmentId;
    const names = Array.from({ length: 7 }, (_, n) => `e2e-sim52-${suffix}-${n}`);

    // Body pinned from EvidenceImportCreateSerializer and EvidenceTranscriptInputSerializer
    // (simulate/serializers/evidence_import.py), the wire SIM-E2E-004 captures, with goal variants.
    const created = await actor.api.post<{ id: string }>(imports(env), {
      source_kind: 'transcript', production: false, goal: 'variants',
      transcripts: names.map((name) => ({
        name, format: 'text', text: `User: ${name}: where is my parcel?\nAgent: It left the depot today.`,
      })),
    });
    const importId = created.id;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ environment, importId, names }) });

    const statuses = async () => Object.fromEntries((await probe.pg<{ status: string; n: string }>(
      `SELECT status, count(*)::text AS n FROM simulate_evidence_import_case WHERE evidence_import_id = $1
        GROUP BY status`, [importId])).map((row) => [row.status, Number(row.n)]));
    const jobs = async () => Number((await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_agent_fix_issue_job WHERE evidence_import_id = $1', [importId]))[0].n);

    // Check 1.
    const variants = await probe.pg<{ variant: number; n: string }>(
      `SELECT variant, count(*)::text AS n FROM simulate_evidence_import_case WHERE evidence_import_id = $1
        GROUP BY variant ORDER BY variant`, [importId]);
    expect(variants.map((row) => [row.variant, Number(row.n)])).toEqual([[0, 7], [1, 7], [2, 7]]);

    // Check 2. Body pinned from EvidenceImportDraftSerializer.
    const drafting = await actor.api.post<Review>(route(env, importId, 'draft/'), { all_pending: true });
    expect(drafting.progress).toMatchObject({
      total: 21, batch_size: 20, drafting: 20, queued: 1, pending: 0, batches_done: 0, batches_total: 2,
    });

    // Check 3.
    const stopped = await actor.api.post<Review>(route(env, importId, 'draft/stop/'), {});
    expect(stopped.progress).toMatchObject({
      stopped: true, stopped_reason: 'user', drafting: 20, queued: 0, pending: 1,
    });
    expect(await statuses()).toEqual({ queued: 20, pending: 1 });

    // Check 4.
    const landed = landEvidenceBatch({ importId });
    await testInfo.attach('landed', { contentType: 'application/json', body: JSON.stringify(landed) });
    const review = await actor.api.get<Review>(route(env, importId, 'review/'));
    expect([review.drafting, review.progress.drafted, review.progress.pending]).toEqual([false, 20, 1]);
    expect(review.epoch_blocker).toBeNull();

    // Check 5. Body pinned from EvidenceImportRunEpochSerializer (case_ids plus the launch rows).
    const kept = review.cases.filter((one) => one.status === 'drafted').slice(0, FEWEST_SCENARIOS).map((one) => one.id);
    const runBody = { case_ids: kept, surfaces: ['prompt'], budget_credits: 500 };
    const running = await actor.api.post<Review>(route(env, importId, 'run-epoch/'), runBody);
    expect(running.epoch?.state).toBe('measuring');
    const jobId = running.epoch!.job_id;
    await testInfo.attach('job', { contentType: 'application/json', body: JSON.stringify({ jobId, kept }) });
    expect(await jobs()).toBe(1);
    expect(await statuses()).toEqual({ added: 3, discarded: 18 });

    // Check 6: the baseline is a run of exactly the kept scenarios.
    const keys = (await probe.pg<{ scenario_key: string }>(
      'SELECT scenario_key FROM simulate_evidence_import_case WHERE id = ANY($1::uuid[]) ORDER BY scenario_key',
      [kept])).map((row) => row.scenario_key);
    const [baselineRow] = await probe.pg<{ id: string; environment_id: string; selected: string; run_test_id: string }>(
      `SELECT r.id::text, r.environment_id::text, r.payload->'metadata'->>'selected_scenario_keys' AS selected,
              r.run_test_id::text
         FROM simulate_agent_fix_issue_job j JOIN simulate_hosted_harness_job r ON r.id = j.baseline_run_id
        WHERE j.id = $1`, [jobId]);
    expect(baselineRow.environment_id).toBe(env);
    expect([...JSON.parse(baselineRow.selected)].sort()).toEqual(keys);

    // Check 7: dispatch_run started the run's gateway workflow.
    const dispatched = readEvidenceBaseline({ importId });
    await testInfo.attach('baseline', { contentType: 'application/json', body: JSON.stringify(dispatched) });
    expect(dispatched.runId).toBe(baselineRow.id);
    expect(dispatched.workflow).toEqual({ id: `hosted-harness-${baselineRow.id}`, status: expect.stringMatching(/^(RUNNING|COMPLETED|FAILED)$/) });
    expect(dispatched.failure).not.toBe('scheduler_unavailable');

    // Check 8: the job and the review point at that run.
    expect([running.epoch?.baseline_run_id, running.epoch?.baseline_run_test_id])
      .toEqual([dispatched.testExecutionId, baselineRow.run_test_id]);

    // Check 9.
    expect(await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody))).toMatchObject({
      status: 409, error: 'evidence_import_in_epoch',
    });
    expect(await jobs()).toBe(1);

    // Check 10.
    const ended = endEvidenceBaseline({ importId });
    await testInfo.attach('ended', { contentType: 'application/json', body: JSON.stringify(ended) });
    const after = await actor.api.get<Review>(route(env, importId, 'review/'));
    expect([after.epoch?.state, after.epoch?.job_id, after.epoch?.ending?.code])
      .toEqual(['ended', jobId, 'issue_epoch_baseline_failed']);
    expect(after.epoch?.ending?.message.endsWith(NEXT_STEP)).toBe(true);
    expect(after.epoch_blocker).toBeNull();

    // Check 11: Run Epoch again on the same kept cases starts a second job.
    const again = await actor.api.post<Review>(route(env, importId, 'run-epoch/'), runBody);
    expect(again.epoch?.state).toBe('measuring');
    const secondJobId = again.epoch!.job_id;
    await testInfo.attach('second job', { contentType: 'application/json', body: JSON.stringify({ secondJobId }) });
    expect(secondJobId).not.toBe(jobId);
    expect(await jobs()).toBe(2);
    expect(await statuses()).toEqual({ added: 3, discarded: 18 });

    // Check 12: its baseline is a new run of exactly the kept scenarios.
    const [secondRow] = await probe.pg<{ id: string; selected: string }>(
      `SELECT r.id::text, r.payload->'metadata'->>'selected_scenario_keys' AS selected
         FROM simulate_agent_fix_issue_job j JOIN simulate_hosted_harness_job r ON r.id = j.baseline_run_id
        WHERE j.id = $1`, [secondJobId]);
    expect(secondRow.id).not.toBe(baselineRow.id);
    expect([...JSON.parse(secondRow.selected)].sort()).toEqual(keys);
  },
);
