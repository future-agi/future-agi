import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  markCustomizationAttemptCleaned,
  reemitCustomizationQuestion,
  seedParkedCustomization,
} from '../../lib/customize-park-seed';

// Browser-side waits: one navigation's or one click's first paint, not a stage.
const UI_READY = 60_000;
// Paths from futureagi/simulate/views/harness_job.py and harness_release.py.
const HARNESS_JOBS = '/simulate/api/harness-jobs';
const CUSTOMIZE = '/simulate/api/harness-releases/customize';
// Copy from frontend/src/sections/simulate/environments/workspace/customize/CustomizeTheCopy.jsx.
const PARKED_BANNER =
  'The builder paused on a question nobody answered. Continue picks up where it left off and asks it again.';
const CONTINUE_BUTTON = 'Continue';
// Copy from frontend/src/sections/simulate/environments/buildEnvironment/console/AskUserQuestionCard.jsx.
const QUESTION_CLOSED_TESTID = 'question-closed';
const SUBMIT_BUTTON = 'Submit';
// Copy from futureagi/simulate/services/harness_releases.py (continue_customization).
const STILL_STOPPING_MSG = 'This copy is still stopping. Try again in a moment.';
// Tables from futureagi/simulate/models/hosted_harness.py.
const JOBS_TABLE = 'simulate_hosted_harness_job';
const CONVERSATIONS_TABLE = 'simulate_hosted_harness_conversation';
const MESSAGES_TABLE = 'simulate_hosted_harness_conversation_message';

interface JobDetailResponse {
  job: {
    metadata: {
      customization_can_continue?: boolean;
    };
  };
}

interface RefusalEnvelope {
  code?: string;
  error?: string;
  message?: string;
  retryable?: boolean;
}

// serialize_job (simulate/services/harness_provider.py): the job's state is under `status`.
interface ContinueResponse {
  status: { state: string };
}

test(
  'SIM-E2E-123: a parked customization copy refuses chat, blocks Continue while stopping, reopens its question, and resumes once cleaned',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-123',
      area: 'simulate',
      userGoal:
        'A user returns to a paused environment-customization copy, sees the closed question and Continue available '
        + 'while chat is closed, gets a clear retryable notice if the previous sandbox is still stopping, sees the '
        + 're-asked question reopen from ClosedSummary into an active card without stale closed_reason, and resumes '
        + 'once cleanup finishes',
      steps: [
        'seed a parked customization copy whose attempt cleanup is still unverified and whose question was closed (e2e/lib/customize-park-seed.ts)',
        'open the copy workspace at /dashboard/simulate/environments/<jobId> and verify Continue and ClosedSummary (question-closed)',
        'read the job detail API to verify customization_can_continue is true',
        'send a chat message to the parked copy and verify 409 conversation_closed with zero persisted user messages',
        'click Continue while attempt cleanup is unverified and verify 409 customization_still_stopping with retryable=true and snackbar copy',
        're-emit the same question message_id before handing off to Temporal and verify closed_reason is cleared in Postgres and UI transitions from question-closed to open radiogroup',
        'mark attempt cleanup verified, click Continue again, and verify 202 queued and Postgres job state leaves parked',
      ],
      backendChecks: [
        'GET /simulate/api/harness-jobs/<id>/ reports job.metadata.customization_can_continue === true on a parked copy',
        'POST /simulate/api/harness-jobs/<id>/conversation/messages/ returns 409 code=conversation_closed and writes 0 user messages',
        'POST /simulate/api/harness-releases/customize/<id>/continue/ returns 409 error=customization_still_stopping retryable=true while cleanup_verified_at is NULL and leaves state=parked',
        're-emitting question_requested with the same message_id clears payload.closed_reason in simulate_hosted_harness_conversation_message',
        'once cleanup_verified_at is set, Continue returns 202 status.state=queued and Postgres job state leaves parked',
      ],
      browserChecks: [
        'CustomizeTheCopy shows the parked pause banner, Continue button, and exactly 1 question-closed summary before re-emit',
        'clicking Continue while stopping displays the still-stopping snackbar message',
        'after question re-emission, question-closed count drops to 0 and the open radiogroup question card with Submit renders',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // About 105 s on a quiet runner; a slow one needs twice as long.
    test.setTimeout(360_000);
    const seed = seedParkedCustomization({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify(seed),
    });

    await test.step('browser: parked copy shows pause banner, Continue button, and closed question summary', async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.jobId}`);
      await expect(page.getByText(PARKED_BANNER, { exact: true })).toBeVisible({
        timeout: UI_READY,
      });
      await expect(
        page.getByRole('button', { name: CONTINUE_BUTTON, exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId(QUESTION_CLOSED_TESTID)).toHaveCount(1, {
        timeout: UI_READY,
      });
    });

    await test.step('api: parked copy reports customization_can_continue === true', async () => {
      const detail = await actor.api.get<JobDetailResponse>(
        `${HARNESS_JOBS}/${seed.jobId}/`,
      );
      expect(detail.job.metadata.customization_can_continue).toBe(true);
    });

    await test.step('api+storage: parked copy refuses chat with 409 conversation_closed and 0 user messages', async () => {
      const refusal = await actor.api.request<RefusalEnvelope>(
        'post',
        `${HARNESS_JOBS}/${seed.jobId}/conversation/messages/`,
        {
          data: {
            content: 'Approve the design proposal while parked.',
            client_request_id: `e2e-parked-msg-${Date.now()}`,
            kind: 'user_message',
          },
        },
      );
      expect(refusal.status).toBe(409);
      expect(refusal.body.code).toBe('conversation_closed');

      const [counts] = await probe.pg<{ n: number }>(
        `SELECT count(*)::int AS n
         FROM ${MESSAGES_TABLE} m
         JOIN ${CONVERSATIONS_TABLE} c ON c.id = m.conversation_id
         WHERE c.job_id = $1 AND m.role = 'user'`,
        [seed.jobId],
      );
      expect(counts?.n).toBe(0);
    });

    await test.step('browser+storage: Continue while stopping returns retryable 409 and shows snackbar', async () => {
      const continuePath = `${CUSTOMIZE}/${seed.jobId}/continue/`;
      const pending = page.waitForResponse(
        (res) =>
          res.url().includes(continuePath) && res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await page
        .getByRole('button', { name: CONTINUE_BUTTON, exact: true })
        .click();
      const response = await pending;
      expect(response.status()).toBe(409);
      const body = (await response.json()) as RefusalEnvelope;
      expect(body.error).toBe('customization_still_stopping');
      expect(body.retryable).toBe(true);

      await expect(
        page.getByText(STILL_STOPPING_MSG, { exact: true }),
      ).toBeVisible({ timeout: UI_READY });

      const [jobRow] = await probe.pg<{ state: string; parked: unknown }>(
        `SELECT state, payload->'metadata'->'customization_parked' AS parked
         FROM ${JOBS_TABLE}
         WHERE id = $1`,
        [seed.jobId],
      );
      expect(jobRow?.state).toBe('parked');
      expect(jobRow?.parked).not.toBeNull();
    });

    // Run question re-emission before Continue dispatches a live Temporal worker
    // (avoiding any race with Distributed's worker-simulation-runner lease).
    await test.step('storage+browser: re-emitting the question clears closed_reason and replaces ClosedSummary with open card', async () => {
      reemitCustomizationQuestion({
        jobId: seed.jobId,
        questionId: seed.questionId,
        prompt: seed.prompt,
      });

      const [msgRow] = await probe.pg<{ has_closed: boolean }>(
        `SELECT (payload ? 'closed_reason') AS has_closed
         FROM ${MESSAGES_TABLE}
         WHERE id = $1`,
        [seed.questionId],
      );
      expect(msgRow?.has_closed).toBe(false);

      await page.reload();
      await expect(page.getByText(PARKED_BANNER, { exact: true })).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByTestId(QUESTION_CLOSED_TESTID)).toHaveCount(0, {
        timeout: UI_READY,
      });
      const openGroup = page.getByRole('radiogroup', { name: seed.prompt });
      await expect(openGroup).toBeVisible({ timeout: UI_READY });
      await expect(
        page.getByRole('button', { name: SUBMIT_BUTTON, exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    });

    await test.step('browser+storage: once attempt cleanup is verified, Continue returns 202 queued and leaves parked state', async () => {
      markCustomizationAttemptCleaned({ attemptId: seed.attemptId });
      const continuePath = `${CUSTOMIZE}/${seed.jobId}/continue/`;
      const pending = page.waitForResponse(
        (res) =>
          res.url().includes(continuePath) && res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await page
        .getByRole('button', { name: CONTINUE_BUTTON, exact: true })
        .click();
      const response = await pending;
      expect(response.status()).toBe(202);
      const body = (await response.json()) as ContinueResponse;
      expect(body.status.state).toBe('queued');

      await expect
        .poll(
          async () => {
            const [jobRow] = await probe.pg<{ state: string }>(
              `SELECT state FROM ${JOBS_TABLE} WHERE id = $1`,
              [seed.jobId],
            );
            return jobRow?.state;
          },
          { timeout: UI_READY },
        )
        .not.toBe('parked');
    });
  },
);
