// Run Epoch is Enterprise-only: the licensed customer's org may use it, an ordinary org gets 402
// (harness/licensed-customer.spec.ts, SET-E2E-009).
import { test, expect } from '../../lib/licensed-customer';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { seedEnvironment } from '../../lib/environment-seed';
import { endEvidenceBaseline, landEvidenceBatch, readEvidenceBaseline } from '../../lib/simulate-seed';

// API-level on purpose: the import review's screens land with the frontend PRs. This flow drives the
// same routes the review calls.
//
// Stand-ins (e2e/lib/evidence_epoch_seed.py, through the platform's own services):
// - the builder, on both stacks (neither starts a builder sandbox): landEvidenceBatch ends the drafting
//   batch with one scenario saved per case, landed through evidence_drafts.land as a finished turn's save
//   lands, then forgets the batch. The stack's sandbox start never returns, so it first ages that start's
//   placeholder claim to its deadline (time planted, not waited out), and forget clears it by its own rule;
// - the runner, on Standalone only: endEvidenceBaseline fails the epoch's baseline run as one that could
//   not be scheduled (fail_unscheduled_run), and advance_issue_job ends the job, as its workflow does.
//   Standalone serves no simulation_runner queue (docker-compose.yml TEMPORAL_EXCLUDED_QUEUES, bin/e2e),
//   so neither the baseline's gateway workflow nor the job's (AgentFixIssueWorkflow, QUEUE_RUNNER,
//   simulate/temporal/client.py start_agent_fix_issue_workflow) ever runs there: the job stays open
//   until the stand-in ends it, and check 9 proves the refusal while it is open.
// - Distributed serves simulation_runner (worker-reading, e2e/stack/docker-compose.e2e.yml), so the
//   runner launches the baseline itself. The environment is seeded there with refuseSourceAtLaunch: its
//   source ref holds "..", which the launch's source acquisition refuses (github_ref_invalid,
//   services/hosted_harness_gateway.py acquire_source_archive) before any fetch, installation read or
//   sandbox call. The refusal is not retryable, so the gateway workflow records it at once
//   (record_hosted_harness_launch_failure: state failed, stage acquiring_source, domain environment),
//   with no network and no wait. The job's workflow then ends the job at its next look
//   (advance_issue_job, agent_fix_issue.py:677-685, every AGENT_FIX_ISSUE_TICK_SECONDS = 60). That
//   look's timing is the runner's, not this flow's, so there the flow waits for the job to end
//   (JOB_ENDS) and checks the refusal the ended job gets by design (check 9); the refusal while the job
//   is open is pinned in pytest (test_a_second_run_epoch_is_refused_while_the_imports_job_is_open,
//   test_evidence_run_epoch.py).
// The environment saves an agent version (seedEnvironment's agentVersion), which Epoch changes.
// Everything else is the product: create, draft, Stop, the review, Run Epoch and its refusals.
// On these stacks the baseline cannot pass (Standalone runs nothing; Distributed refuses its source), so
// this flow covers an Epoch that ended by its baseline failing. Coverage it does not claim, pinned in pytest instead: Run Epoch
// after a COMPLETED Epoch (test_after_a_completed_epoch_the_review_says_to_import_more_evidence), a
// second Epoch from a kept repeat (test_a_kept_repeat_runs_again_in_a_second_epoch_after_a_completed_one), both in
// simulate/tests/test_evidence_run_epoch.py, and the cap on sources (test_evidence_review_api.py).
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
// 9. Standalone: end the baseline before the repeat: the repeat is refused for nothing left, not the
//    open job. Distributed: expect evidence_import_in_epoch there: the ended job's repeat is refused
//    for nothing left.
// 10. Standalone: skip the runner stand-in: the review's epoch still measures. Distributed: expect the
//    review's epoch to measure: the runner's workflow ended it.
// 11. send the third Run Epoch with no case_ids: the serializer refuses it (400), not the next step.
// 12. (product side) the running backend's nothing-to-run message replaced by its code: the review's
//     blocker no longer reads in product words.
// 13. Distributed: seed without refuseSourceAtLaunch: the launch fetches the ref from github.com instead.
//     Where that fetch fails fast (repository or ref not found), the baseline's failure is not
//     github_ref_invalid; where it hangs or is retried (300 s per git command, two attempts), the job
//     does not end within JOB_ENDS and the wait fails first: the network dependence this option removes.

// Routes, pinned from simulate/views/harness_environment.py.
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;
const route = (env: string, id: string, tail: string) => `${imports(env)}${id}/${tail}`;
// Copy, pinned from simulate/services/agent_fix_issue.py (_nothing_to_run, _next_step).
const NEXT_STEP = 'Import more evidence, then run Epoch.';
const NOTHING_TO_RUN = `Nothing in this import is left to run. ${NEXT_STEP}`;
// Only Standalone leaves the epoch's job open until the runner stand-in ends it (see the header).
const STANDALONE = process.env.E2E_STACK === 'standalone';
// Distributed: how long the job may take to end after Run Epoch. The baseline fails within seconds of
// dispatch (one launch attempt refused before any fetch, then the failure record: database and Temporal
// work inside the stack). The job's workflow looks once as it starts, which can be before that failure,
// then every AGENT_FIX_ISSUE_TICK_SECONDS (60, simulate/temporal/constants.py), so its second look,
// about 60 s + a few seconds of scheduling and the look itself after dispatch, ends the job. The poll
// starts after checks 6-8, so it needs at most ~65 s, plus one 5 s poll interval: ~70 s. 90 s leaves
// ~20 s over that. Test budget (setTimeout 360 s): seed ~30 s + builder stand-in up to 150 s + this
// 90 s = 270 s, leaving 90 s for the API calls, the baseline read and the probes. A job that misses the
// second look ends at the third, ~125 s after dispatch. The poll's 90 s count from its own start, after
// checks 5-8, so whether that job still passes depends on how long those checks took: if the poll
// started more than ~35 s after dispatch it passes, else it fails. Either way a stalled runner shows in
// the 'ended' attachment and check 10.
const JOB_ENDS = { timeout: 90_000, intervals: [2000, 5000] };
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
  'SIM-E2E-054: a person drafts an import in batches, stops it, runs an Epoch from its review and gets the next step once it ends',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-054',
      area: 'simulate',
      userGoal:
        'A person imports seven transcripts as variants, drafts them in batches, stops drafting and runs an Epoch from the import\'s review; on Standalone (nothing runs the Epoch) a second one is refused while it is open; once it ends a second one is refused for nothing left and the review gives the next step',
      steps: [
        'seed a built, versioned environment whose agent has a saved version (lib/environment-seed.ts)',
        'import seven transcripts with the variants goal',
        'draft every waiting case',
        'stop drafting',
        'the builder stand-in lands the batch drafting now',
        'read the review',
        'run Epoch from the review, keeping three drafted cases',
        'Standalone: run Epoch again while the job is open, then the runner stand-in ends the baseline',
        'Distributed: the runner\'s launch refuses the seeded source, failing the baseline, and the job\'s workflow ends the job, then run Epoch again',
        'read the review and run Epoch a third time',
      ],
      backendChecks: [
        'the import holds 21 cases, seven sources and two variants of each, in simulate_evidence_import_case',
        'drafting counts cases, variants included: one batch drafts 20 and one case waits, two batches in all',
        'Stop answers stopped with reason user; the batch in flight keeps its 20 cases and the waiting one is pending again',
        'once the batch lands the review shows 20 drafted cases, one pending, nothing drafting, and no epoch blocker',
        'Run Epoch answers a measuring epoch (on Distributed it may already have ended), one simulate_agent_fix_issue_job row links the import, the three kept cases are added and the other 18 discarded',
        "the epoch's baseline is a new run of the environment frozen with exactly the kept cases' scenarios (simulate_hosted_harness_job)",
        "the baseline run is dispatched: its gateway workflow hosted-harness-<run id> exists in Temporal, read in the backend",
        "the job's baseline is that run, and the review's epoch shows its test execution and run test",
        'Standalone: a second Run Epoch while that job is open is refused with evidence_import_in_epoch; Distributed: the job ends with issue_epoch_baseline_failed once the runner\'s launch refuses the seeded source (baseline failed, github_ref_invalid at acquiring_source), and a second Run Epoch is refused with evidence_nothing_to_run; no second job is made',
        'once the baseline fails the review shows the epoch ended with issue_epoch_baseline_failed and "Import more evidence, then run Epoch.", and its epoch blocker is evidence_nothing_to_run with that next step',
        'a third Run Epoch is refused with evidence_nothing_to_run and the same next step, and no second job is made',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // Environment seed (~30 s), the builder stand-in (up to 150 s while the forget activity settles the batch),
    // the runner stand-in (~10 s; on Distributed the wait for the job's own workflow to end the job instead,
    // up to JOB_ENDS, see its budget) and twelve API calls.
    test.setTimeout(360_000);
    const suffix = redactionSafeSuffix(testInfo.workerIndex);
    const environment = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim52-env-${suffix}`,
      // Distributed's runner launches the baseline: refused at once, with no fetch (see the header).
      agentVersion: true, refuseSourceAtLaunch: !STANDALONE,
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
    // Distributed: the refused baseline and the job workflow's first look can both land before this
    // response is read, so the epoch may already have ended there; check 10 pins the ending.
    if (STANDALONE) expect(running.epoch?.state).toBe('measuring');
    else expect(['measuring', 'ended']).toContain(running.epoch?.state);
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

    if (STANDALONE) {
      // Check 9: nothing serves the job's workflow here, so the job is open (phase MEASURING,
      // selectors/agent_fix_issue.py issue_job_phase/is_open) until the stand-in below ends it: run-epoch's
      // _editable_import refuses the repeat for that open job (views/harness_environment.py:472-477, before
      // run_import_epoch's own check, services/agent_fix_issue.py:483-487).
      expect(await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody))).toMatchObject({
        status: 409, error: 'evidence_import_in_epoch',
      });
      expect(await jobs()).toBe(1);

      // The runner stand-in (check 10's deliberate failure skips it).
      const ended = endEvidenceBaseline({ importId });
      await testInfo.attach('ended', { contentType: 'application/json', body: JSON.stringify(ended) });
    } else {
      // Distributed: the runner serves the baseline and the job's workflow; the baseline's launch refuses
      // the seeded source before any fetch, so the run fails, and the workflow's next look ends the job
      // (advance_issue_job, services/agent_fix_issue.py:677-685). Wait for that ending, then check it is
      // _baseline_failed (agent_fix_issue.py:726-730). A launch needs a COMPLETED baseline with judged
      // scenarios (681-690), which no guest gives here, and the only other ending, issue_epoch_timed_out,
      // needs _BASELINE_PATIENCE (12 h).
      const ending = async () => (await probe.pg<{ code: string | null }>(
        "SELECT ending->>'code' AS code FROM simulate_agent_fix_issue_job WHERE id = $1", [jobId]))[0].code;
      await expect.poll(ending, JOB_ENDS).not.toBeNull();
      expect(await ending()).toBe('issue_epoch_baseline_failed');
      const [baselineRun] = await probe.pg<{ state: string; code: string | null; stage: string | null; domain: string | null }>(
        `SELECT state, failure->>'code' AS code, failure->>'stage' AS stage, failure->>'domain' AS domain
           FROM simulate_hosted_harness_job WHERE id = $1`, [baselineRow.id]);
      await testInfo.attach('ended', { contentType: 'application/json', body: JSON.stringify(baselineRun) });
      // The same ending also covers a COMPLETED run that judged no scenario (agent_fix_issue.py:681-684);
      // this flow's baseline must have failed, and by the runner's own launch refusing the seeded ref: the
      // launch activity raises github_ref_invalid as a non-retryable refusal in the environment domain
      // (simulate/temporal/activities/hosted_harness_gateway.py, _refusal_domain), and the gateway workflow's
      // record_hosted_harness_launch_failure sets the run FAILED with that code at stage acquiring_source
      // (temporal/workflows/hosted_harness_gateway_workflow.py). Not scheduler_unavailable, the Standalone
      // stand-in's failure (fail_unscheduled_run), nor a fetch's github_repository_not_found.
      expect(baselineRun).toEqual({
        state: 'failed', code: 'github_ref_invalid', stage: 'acquiring_source', domain: 'environment',
      });

      // Check 9: the job ended, so import_open_job finds none (is_open: an ENDED phase is not open) and
      // the repeat goes on to _nothing_to_run (agent_fix_issue.py:483-489, 442-454): Run Epoch added the
      // three kept cases and discarded the rest (check 5), so no case is runnable or open.
      expect(await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody))).toEqual({
        status: 409, error: 'evidence_nothing_to_run', message: NOTHING_TO_RUN,
      });
      expect(await jobs()).toBe(1);
    }

    // Check 10.
    const after = await actor.api.get<Review>(route(env, importId, 'review/'));
    expect([after.epoch?.state, after.epoch?.job_id, after.epoch?.ending?.code])
      .toEqual(['ended', jobId, 'issue_epoch_baseline_failed']);
    expect(after.epoch?.ending?.message.endsWith(NEXT_STEP)).toBe(true);
    expect(after.epoch_blocker).toEqual({ code: 'evidence_nothing_to_run', message: NOTHING_TO_RUN });

    // Check 11: the refusal says the same next step as the review, in the same words.
    const third = await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody));
    expect(third).toEqual({ status: 409, error: 'evidence_nothing_to_run', message: NOTHING_TO_RUN });
    expect(third.message).toBe(after.epoch_blocker?.message);
    expect(await jobs()).toBe(1);
  },
);
