import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { landEvidenceBatch } from '../../lib/simulate-seed';

// API-level on purpose: the import review's screens land with the frontend PRs. This flow drives the
// same routes the review calls.
//
// One stand-in, because this stack starts no builder sandbox: landEvidenceBatch
// (e2e/lib/evidence_epoch_seed.py) ends the drafting batch with one scenario saved per case, landed
// through evidence_drafts.land as a finished turn's save lands, then forgets the batch. The stack's
// sandbox start never returns, so the stand-in first ages that start's placeholder claim to its
// deadline (time planted, not waited out), and forget clears it by its own rule. Everything else is
// the product: create, draft, Stop, the review and Run Epoch's refusal.
//
// Coverage this flow does not claim: Run Epoch success, the refusal while the import's job is open,
// and the next step once nothing is left to run are pinned in pytest
// (simulate/tests/test_evidence_run_epoch.py: test_run_epoch_over_http_makes_one_job_of_the_import_and_no_second,
// test_a_second_run_epoch_is_refused_while_the_imports_job_is_open,
// test_after_a_completed_epoch_the_review_says_to_import_more_evidence,
// test_a_kept_repeat_runs_again_in_a_second_epoch_after_a_completed_one). A real Epoch here needs a
// versioned-agent seeder: TH-11421. The cap on sources is test_evidence_review_api.py's.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. import six transcripts: the import holds 18 cases.
// 2. draft only the seven sources (case_ids of variant 0, not all_pending): one batch of seven.
// 3. skip the Stop call: the review is not stopped.
// 4. land nothing (skip the stand-in): the review has no drafted case.
// 5. keep the pending case instead of the drafted ones: the refusal is evidence_case_not_drafted,
//    not the review's blocker.

// Routes, pinned from simulate/views/harness_environment.py.
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;
const route = (env: string, id: string, tail: string) => `${imports(env)}${id}/${tail}`;
// simulate/selectors/agent_fix.py unversioned_blocker: a seeded environment saves no agent version.
const UNVERSIONED = 'environment_agent_unversioned';

// EvidenceImportReviewSerializer, the fields this flow reads.
interface Review {
  id: string;
  drafting: boolean;
  progress: {
    total: number; pending: number; queued: number; drafting: number; drafted: number;
    batch_size: number; batches_done: number; batches_total: number; stopped: boolean; stopped_reason: string | null;
  };
  epoch_blocker: { code: string; message: string } | null;
  epoch: { state: string } | null;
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
  'SIM-E2E-052: a person drafts an import in batches, stops it, reviews it, and Run Epoch refuses with what the review says blocks it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-052',
      area: 'simulate',
      userGoal:
        'A person imports seven transcripts as variants, drafts them in batches, stops drafting, reviews the drafts, and Run Epoch refuses with the same reason the review shows',
      steps: [
        'seed a built, versioned environment (lib/environment-seed.ts)',
        'import seven transcripts with the variants goal',
        'draft every waiting case',
        'stop drafting',
        'the builder stand-in lands the batch drafting now',
        'read the review',
        'run Epoch from the review, keeping three drafted cases',
      ],
      backendChecks: [
        'the import holds 21 cases, seven sources and two variants of each, in simulate_evidence_import_case',
        'drafting counts cases, variants included: one batch drafts 20 and one case waits, two batches in all',
        'Stop answers stopped with reason user; the batch in flight keeps its 20 cases and the waiting one is pending again',
        'once the batch lands the review shows 20 drafted cases, one pending, nothing drafting, and its epoch blocker environment_agent_unversioned',
        'Run Epoch is refused with the review\'s blocker code and message, makes no simulate_agent_fix_issue_job row, and leaves every case as it was',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // Environment seed (~30 s), the builder stand-in (~10 s), seven API calls.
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
    expect(review.epoch).toBeNull();
    expect(review.epoch_blocker?.code).toBe(UNVERSIONED);

    // Check 5. Body pinned from EvidenceImportRunEpochSerializer (case_ids plus the launch rows).
    const kept = review.cases.filter((one) => one.status === 'drafted').slice(0, 3).map((one) => one.id);
    const runBody = { case_ids: kept, surfaces: ['prompt'], budget_credits: 500 };
    const refusal = await refused(actor.api.post(route(env, importId, 'run-epoch/'), runBody));
    expect([refusal.error, refusal.message]).toEqual([review.epoch_blocker!.code, review.epoch_blocker!.message]);
    const jobs = await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_agent_fix_issue_job WHERE evidence_import_id = $1', [importId]);
    expect(Number(jobs[0].n)).toBe(0);
    expect(await statuses()).toEqual({ drafted: 20, pending: 1 });
  },
);
