import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { endEvidenceBaseline, landEvidenceBatch } from '../../lib/simulate-seed';

// API-level on purpose: the import review's screens land with the frontend PRs. This flow drives the
// same routes the review calls.
//
// Two stand-ins, because this stack starts no builder sandbox and no simulation runner
// (e2e/lib/evidence_epoch_seed.py, through the platform's own services):
// - the builder: landEvidenceBatch ends the drafting batch with one scenario saved per case, landed
//   through evidence_drafts.land, as a finished turn's save lands;
// - the runner: endEvidenceBaseline fails the epoch's baseline run as one that could not be
//   scheduled, and advance_issue_job ends the job, as its workflow does.
// Everything else is the product: create, draft, stop, the review, Run Epoch and its refusals.
// Coverage this flow does not claim: an epoch that launches after a passing baseline, and a second
// Epoch from a kept repeat (simulate/tests/test_evidence_run_epoch.py), and the cap on sources
// (test_evidence_review_api.py).
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. import six transcripts: the import holds 18 cases.
// 2. draft only the seven sources (case_ids of variant 0, not all_pending): one batch of seven.
// 3. skip the Stop call: the review is not stopped.
// 4. keep two drafted cases: Run Epoch refuses too few scenarios.
// 5. end the baseline before the repeat: the repeat is refused for nothing left, not the open job.
// 6. skip the baseline stand-in: the review's epoch still measures.
// 7. a third Run Epoch before the baseline ends: refused for the open job, not nothing left.

// Routes, pinned from simulate/views/harness_environment.py.
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;
const route = (env: string, id: string, tail: string) => `${imports(env)}${id}/${tail}`;
// Copy, pinned from simulate/services/agent_fix_issue.py (_nothing_to_run, _again).
const NEXT_STEP = 'Import more evidence, then run Epoch.';
const NOTHING_TO_RUN = `Nothing in this import is left to run. ${NEXT_STEP}`;
// simulate/selectors/agent_fix.py fewest_failing_cases(): ceil(AGENT_FIX_MIN_FAILING_CASES 12 / 4).
const FEWEST_SCENARIOS = 3;

// EvidenceImportReviewSerializer, the fields this flow reads.
interface Review {
  id: string;
  drafting: boolean;
  progress: {
    total: number; pending: number; queued: number; drafting: number; drafted: number; added: number;
    batch_size: number; batches_done: number; batches_total: number; stopped: boolean; stopped_reason: string | null;
  };
  epoch_blocker: { code: string; message: string } | null;
  epoch: { state: string; job_id: string; ending: { code: string; message: string } | null } | null;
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
  'SIM-E2E-052: a person drafts an import in batches, stops it, runs an Epoch from its review and gets the next step once it ends',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-052',
      area: 'simulate',
      userGoal:
        'A person imports seven transcripts as variants, drafts them in batches, stops drafting, runs an Epoch from the import\'s review, is refused a second one while it is open, and once it ends the review gives the next step',
      steps: [
        'seed a built, versioned environment (lib/environment-seed.ts)',
        'import seven transcripts with the variants goal',
        'draft every waiting case',
        'stop drafting',
        'the builder stand-in lands the batch drafting now',
        'run Epoch from the review, keeping three drafted cases',
        'run Epoch again',
        'the runner stand-in ends the baseline',
        'read the review and run Epoch a third time',
      ],
      backendChecks: [
        'the import holds 21 cases, seven sources and two variants of each, in simulate_evidence_import_case',
        'drafting counts cases, variants included: one batch drafts 20 and one case waits, two batches in all',
        'Stop answers stopped with reason user; the batch in flight keeps its 20 cases and the waiting one is pending again',
        'Run Epoch answers a measuring epoch, one simulate_agent_fix_issue_job row links the import, the three kept cases are added and the other 18 discarded',
        'a second Run Epoch while that job is open is refused with evidence_import_in_epoch, and no second job is made',
        'once the baseline fails the review shows the epoch ended with issue_epoch_baseline_failed and "Import more evidence, then run Epoch.", and its epoch blocker is evidence_nothing_to_run with that next step',
        'a third Run Epoch is refused with evidence_nothing_to_run and the same next step, and no second job is made',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // Environment seed (~30 s), two container stand-ins (~10 s each), ten API calls.
    test.setTimeout(240_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(16)}`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim52-env-${suffix}`,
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

    const landed = landEvidenceBatch({ importId });
    expect(landed.drafted).toHaveLength(20);
    const review = await actor.api.get<Review>(route(env, importId, 'review/'));
    expect([review.drafting, review.progress.drafted, review.progress.pending]).toEqual([false, 20, 1]);
    expect(review.epoch_blocker).toBeNull();
    const kept = review.cases.filter((one) => one.status === 'drafted').slice(0, FEWEST_SCENARIOS).map((one) => one.id);

    // Check 4. Body pinned from EvidenceImportRunEpochSerializer (case_ids plus the launch rows).
    const runBody = { case_ids: kept, surfaces: ['prompt'], budget_credits: 500 };
    const running = await actor.api.post<Review>(route(env, importId, 'run-epoch/'), runBody);
    expect(running.epoch?.state).toBe('measuring');
    const jobId = running.epoch!.job_id;
    await testInfo.attach('job', { contentType: 'application/json', body: JSON.stringify({ jobId, kept }) });
    expect(await jobs()).toBe(1);
    expect(await statuses()).toEqual({ added: 3, discarded: 18 });

    // Check 5.
    expect(await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody))).toMatchObject({
      status: 409, error: 'evidence_import_in_epoch',
    });
    expect(await jobs()).toBe(1);

    // Check 6.
    const ended = endEvidenceBaseline({ importId });
    expect(ended.jobId).toBe(jobId);
    const after = await actor.api.get<Review>(route(env, importId, 'review/'));
    expect(after.epoch?.state).toBe('ended');
    expect(after.epoch?.ending?.code).toBe('issue_epoch_baseline_failed');
    expect(after.epoch?.ending?.message.endsWith(NEXT_STEP)).toBe(true);
    expect(after.epoch_blocker).toEqual({ code: 'evidence_nothing_to_run', message: NOTHING_TO_RUN });

    // Check 7.
    expect(await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody))).toEqual({
      status: 409, error: 'evidence_nothing_to_run', message: NOTHING_TO_RUN,
    });
    expect(await jobs()).toBe(1);
  },
);
