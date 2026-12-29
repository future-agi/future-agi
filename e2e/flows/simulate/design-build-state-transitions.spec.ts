import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  failDesignUnfinished,
  seedDesignProposal,
} from '../../lib/customize-park-seed';

// Browser-side waits: one navigation's or one click's first paint, not a stage.
const UI_READY = 60_000;
// Paths from futureagi/simulate/views/harness_job.py and harness_release.py.
const HARNESS_JOBS = '/simulate/api/harness-jobs';
const CUSTOMIZE = '/simulate/api/harness-releases/customize';
// Copy from frontend/src/sections/simulate/environments/design/DesignReview.jsx.
const REVIEW_HEADING = 'Review the design';
const APPROVE_AND_BUILD = 'Approve and build';
// Copy from frontend/src/api/simulate-environments/workspaceChat.js (NO_WORKSPACE)
// and frontend/src/sections/simulate/environments/buildEnvironment/console/BuilderConsole.jsx.
const NO_WORKSPACE_PLACEHOLDER =
  "This run has no saved workspace to restore, so chat isn't available.";
const SEND_BUTTON = 'Send';
// Refusal message from futureagi/simulate/services/harness_provider.py (design_unfinished).
const DESIGN_CONTINUE_MSG =
  'This design stopped before it was finished; continue it to carry on.';
// Tables from futureagi/simulate/models/hosted_harness.py.
const JOBS_TABLE = 'simulate_hosted_harness_job';
const CONVERSATIONS_TABLE = 'simulate_hosted_harness_conversation';
const MESSAGES_TABLE = 'simulate_hosted_harness_conversation_message';

interface RefusalEnvelope {
  code?: string;
  error?: string;
  message?: string;
  retryable?: boolean;
}

test(
  'SIM-E2E-124: a large ALK propose_design card renders and persists cleanly, and ended designs enforce terminal action guards',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-124',
      area: 'simulate',
      userGoal:
        'A user reviewing a full >16 KiB / >1k-character ALK design proposal sees every proposed tool and approval '
        + 'action rendered in the design review panel, and once the design ends unfinished the backend refuses new '
        + 'chat messages, treats cancel idempotently, rejects customization continue with 404, and locks approval '
        + 'and composer controls in the browser',
      steps: [
        'seed a scratch design job with the golden >16 KiB / >1k-char ALK propose_design event (e2e/lib/customize-park-seed.ts)',
        'open the design workspace at /dashboard/simulate/environments/<jobId>',
        'verify the DesignReview Tools section renders first and last tool names and an enabled Approve and build action',
        'verify Postgres stores the full >16 KiB payload and non-null blocking_input.design_proposal',
        'send a message while the question is open (202), then end the design with design_unfinished via the cleanup service',
        'verify send_message now returns 409 conversation_closed without mutating user-message count, cancel returns 200 idempotently, and customization continue returns 404',
        'reload the page, wait for the Review the design panel, and unconditionally assert Approve and build, the unavailable chat composer, and Send are disabled',
      ],
      backendChecks: [
        'simulate_hosted_harness_conversation_message persists octet_length(payload::text) > 16384 and length(payload->>prompt) > 1000',
        'simulate_hosted_harness_conversation.blocking_input->design_proposal is non-null',
        'POST /simulate/api/harness-jobs/<id>/conversation/messages/ returns 202 while running, then 409 code=conversation_closed after design_unfinished with unchanged user-message count',
        'POST /simulate/api/harness-jobs/<id>/cancel/ on the failed design returns 200 and leaves the job row unchanged',
        'POST /simulate/api/harness-releases/customize/<id>/continue/ on a design job returns 404',
      ],
      browserChecks: [
        'DesignReview Tools section renders the first and last proposed tool short names with their Remove buttons',
        'Approve and build is visible and enabled while the design proposal is open',
        'after reloading the ended design, Approve and build, the unavailable composer textbox, and Send are all disabled',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(180_000);
    const seed = seedDesignProposal({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify(seed),
    });

    await test.step('browser: golden propose_design card renders tool names inside DesignReview Tools section and Approve and build', async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.jobId}`);
      await expect(page.getByText(REVIEW_HEADING, { exact: true })).toBeVisible({
        timeout: UI_READY,
      });

      // Scope to the Tools PlanRow inside DesignReview (Remove <tool> buttons
      // exist only on the proposal card, never in chat prose or rules text).
      const firstRemove = page.getByRole('button', {
        name: `Remove ${seed.firstTool}`,
        exact: true,
      });
      const lastRemove = page.getByRole('button', {
        name: `Remove ${seed.lastTool}`,
        exact: true,
      });
      await expect(firstRemove).toBeVisible({ timeout: UI_READY });
      await expect(lastRemove).toBeVisible({ timeout: UI_READY });

      const toolsSection = page
        .locator('div')
        .filter({ has: page.locator('p', { hasText: /^Tools\d+$/ }) })
        .filter({ has: firstRemove })
        .filter({ has: lastRemove })
        .last();
      await expect(toolsSection.getByText(seed.firstTool).first()).toBeVisible({
        timeout: UI_READY,
      });
      await expect(toolsSection.getByText(seed.lastTool).first()).toBeVisible({
        timeout: UI_READY,
      });

      const approveBtn = page.getByRole('button', {
        name: APPROVE_AND_BUILD,
        exact: true,
      });
      await expect(approveBtn).toBeVisible({ timeout: UI_READY });
      await expect(approveBtn).toBeEnabled({ timeout: UI_READY });
    });

    await test.step('storage: full >16 KiB / >1k-char propose_design payload persisted in Postgres', async () => {
      const [msgRow] = await probe.pg<{
        payload_bytes: number;
        prompt_len: number;
      }>(
        `SELECT octet_length(payload::text)::int AS payload_bytes,
                length(payload->>'prompt')::int AS prompt_len
         FROM ${MESSAGES_TABLE}
         WHERE id = $1`,
        [seed.messageId],
      );
      expect(msgRow?.payload_bytes).toBeGreaterThan(16384);
      expect(msgRow?.prompt_len).toBeGreaterThan(1000);

      const [convRow] = await probe.pg<{ proposal: unknown }>(
        `SELECT blocking_input->'design_proposal' AS proposal
         FROM ${CONVERSATIONS_TABLE}
         WHERE job_id = $1`,
        [seed.jobId],
      );
      expect(convRow?.proposal).not.toBeNull();
    });

    await test.step('api+storage: open design accepts chat (202), ended design refuses chat (409 conversation_closed)', async () => {
      const openSend = await actor.api.request(
        'post',
        `${HARNESS_JOBS}/${seed.jobId}/conversation/messages/`,
        {
          data: {
            content: 'Keep the 60-day Platinum return window.',
            client_request_id: `e2e-design-open-${Date.now()}`,
            kind: 'user_message',
          },
        },
      );
      expect(openSend.status).toBe(202);

      const [beforeCount] = await probe.pg<{ n: number }>(
        `SELECT count(*)::int AS n
         FROM ${MESSAGES_TABLE} m
         JOIN ${CONVERSATIONS_TABLE} c ON c.id = m.conversation_id
         WHERE c.job_id = $1 AND m.role = 'user'`,
        [seed.jobId],
      );
      expect(beforeCount?.n).toBe(1);

      const ended = failDesignUnfinished({ attemptId: seed.attemptId });
      expect(ended.state).toBe('failed');
      expect(ended.failure?.code).toBe('design_unfinished');

      const closedSend = await actor.api.request<RefusalEnvelope>(
        'post',
        `${HARNESS_JOBS}/${seed.jobId}/conversation/messages/`,
        {
          data: {
            content: 'Try sending after design ended.',
            client_request_id: `e2e-design-closed-${Date.now()}`,
            kind: 'user_message',
          },
        },
      );
      expect(closedSend.status).toBe(409);
      expect(closedSend.body.code).toBe('conversation_closed');
      expect(closedSend.body.message).toContain(DESIGN_CONTINUE_MSG);

      const [afterCount] = await probe.pg<{ n: number }>(
        `SELECT count(*)::int AS n
         FROM ${MESSAGES_TABLE} m
         JOIN ${CONVERSATIONS_TABLE} c ON c.id = m.conversation_id
         WHERE c.job_id = $1 AND m.role = 'user'`,
        [seed.jobId],
      );
      expect(afterCount?.n).toBe(beforeCount?.n);
    });

    await test.step('api+storage: cancel on failed design is idempotent (200) and customization continue returns 404', async () => {
      const [beforeJob] = await probe.pg<{
        state: string;
        failure: unknown;
        cancel_requested_at: string | null;
      }>(
        `SELECT state, failure, cancel_requested_at
         FROM ${JOBS_TABLE}
         WHERE id = $1`,
        [seed.jobId],
      );

      const cancelRes = await actor.api.request(
        'post',
        `${HARNESS_JOBS}/${seed.jobId}/cancel/`,
        { data: { reason: 'user_canceled' } },
      );
      expect(cancelRes.status).toBe(200);

      const [afterJob] = await probe.pg<{
        state: string;
        failure: unknown;
        cancel_requested_at: string | null;
      }>(
        `SELECT state, failure, cancel_requested_at
         FROM ${JOBS_TABLE}
         WHERE id = $1`,
        [seed.jobId],
      );
      expect(afterJob).toEqual(beforeJob);

      const continueRes = await actor.api.request<RefusalEnvelope>(
        'post',
        `${CUSTOMIZE}/${seed.jobId}/continue/`,
        { data: {} },
      );
      expect(continueRes.status).toBe(404);
    });

    await test.step('browser: after reload, ended design unconditionally disables approval and chat composer controls', async () => {
      await page.reload();
      await expect(page.getByText(REVIEW_HEADING, { exact: true })).toBeVisible({
        timeout: UI_READY,
      });

      const approveBtn = page.getByRole('button', {
        name: APPROVE_AND_BUILD,
        exact: true,
      });
      await expect(approveBtn).toBeVisible({ timeout: UI_READY });
      await expect(approveBtn).toBeDisabled({ timeout: UI_READY });

      const composer = page.getByPlaceholder(NO_WORKSPACE_PLACEHOLDER);
      await expect(composer).toBeVisible({ timeout: UI_READY });
      await expect(composer).toBeDisabled({ timeout: UI_READY });

      const sendBtn = page.getByRole('button', {
        name: SEND_BUTTON,
        exact: true,
      });
      await expect(sendBtn).toBeVisible({ timeout: UI_READY });
      await expect(sendBtn).toBeDisabled({ timeout: UI_READY });
    });
  },
);
