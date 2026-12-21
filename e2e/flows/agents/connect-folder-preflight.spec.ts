import { fileURLToPath } from 'node:url';
import { test, expect } from '../../lib/fixtures';
import { test as journeyTest, signInThroughPage } from '../../lib/page-sign-in';
import { AGENT_SOURCE_DIR, AGENT_SOURCE_NAME } from '../../lib/agent-source';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

test.skip(process.env.E2E_STACK === 'standalone', 'agent reading runs on worker-reading and mock-daytona in the distributed E2E stack');

// frontend/src/routes/sections/dashboard.jsx (agents › connect) and connectSources.js UPLOAD_SOURCE.
const CONNECT_UPLOAD = '/dashboard/agents/connect?source=upload';
// frontend/src/api/harness/harness.js sourcesPath and preflightPath.
const SOURCES_PATH = '/simulate/api/harness-jobs/sources/';
const PREFLIGHT_PATH = '/simulate/api/harness-jobs/preflight/';
// e2e/fixtures/agent-source/main.py mentions this key only in a comment.
const COMMENTED_KEY = 'ANTHROPIC_API_KEY';
// e2e/stack/mock-daytona/server.mjs: the one agent every scan finds.
const FOUND_AGENT = 'support_agent';
// frontend/src/sections/agent-playground/connect/ConnectAgentSteps.jsx AgentDetails: the Name
// field's label is not linked to its input, so its placeholder is the only stable handle.
const NAME_PLACEHOLDER = 'Support agent';
const UI_READY = 60_000;
// simulate/models/agent_scan.py: the states a scan ends in other than found.
const SCAN_ENDED = ['none', 'error', 'failed'];

interface PreflightResponse {
  ready_to_submit: boolean;
  credentials: { requirements: { environment_name: string; required: boolean; status: string }[] };
}

interface StaticPreflightCheck {
  id: string;
  status: string;
  detail?: string | null;
  reason_code?: string | null;
}

interface StaticPreflightResponse {
  ready_to_submit: boolean;
  elapsed_ms?: number;
  checks?: StaticPreflightCheck[];
}

// e2e/fixtures/go-agent-source: Go-only fixture for static source-language blocker check.
const GO_AGENT_SOURCE_DIR = fileURLToPath(new URL('../../fixtures/go-agent-source', import.meta.url));
// frontend/src/utils/axios.js endpoints.agentDefinitions.connectAvailability.
const AVAILABILITY_PATH = '/simulate/agents/connect/availability/';
const STATIC_PREFLIGHT_BUDGET_MS = 5_000;

test(
  'AGENT-E2E-003: connecting an agent from a folder asks only for the keys its code reads, then Connect enables',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-003',
      area: 'agents',
      userGoal: 'A developer connects an agent from a folder, and the check asks only for the keys the agent\'s code reads before Connect enables',
      steps: [
        'open Agents › New agent › Upload a folder',
        'choose the agent folder and wait for the upload',
        'find agents and pick the one found',
        'name it and run preflight',
        'see preflight pass without asking for a key the code only mentions in a comment',
        'connect the agent and land on its page',
      ],
      backendChecks: [
        'the preflight response the page received is ready to submit and does not name the commented key',
        'the scan of the uploaded folder reached found in PG simulate_agent_scan, scoped to the actor org',
        'exactly one PG simulate_agent_definition row has the minted name in the actor org after Connect',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(360_000);
    const agentName = `e2e-agent3-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    let sourceId = '';
    await test.step('upload the agent folder', async () => {
      await page.goto(CONNECT_UPLOAD, { waitUntil: 'domcontentloaded' });
      const uploaded = page.waitForResponse(
        (r) => r.url().endsWith(SOURCES_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await page.locator('input[type="file"][webkitdirectory]').setInputFiles(AGENT_SOURCE_DIR);
      const response = await uploaded;
      expect(response.status()).toBe(201);
      sourceId = (await response.json()).source_id;
      await testInfo.attach('seeded-source', { contentType: 'application/json',
        body: JSON.stringify({ sourceId, agentName, organizationId: actor.organizationId }) });
    }, { timeout: UI_READY });

    await test.step('the agent in the folder is listed under it, then continue', async () => {
      await expect(page.getByRole('button', { name: 'Find agents' })).toHaveCount(0);
      // The upload's scan, read in storage: an ended scan never lists the agent, so stop at
      // once and name its failure instead of waiting out the page.
      await expect.poll(async () => {
        const [scan] = await probe.pg<{ status: string; code: string | null }>(
          `SELECT status, failure->>'code' AS code FROM simulate_agent_scan
            WHERE organization_id = $1 AND source->>'archive_artifact_id' = $2`,
          [actor.organizationId, sourceId]);
        if (scan && SCAN_ENDED.includes(scan.status)) {
          throw new Error(`scan of ${sourceId} ended ${scan.status}: ${scan.code ?? 'no failure code'}`);
        }
        return scan?.status;
      }, POLL.ASYNC_JOB).toBe('found');
      await expect(page.getByText('We found 1 agent')).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId('connect-upload-dropzone')).toBeVisible();
      await page.getByText(FOUND_AGENT, { exact: true }).click();
      await page.getByRole('button', { name: 'Continue' }).click();
    }, { timeout: UI_READY + POLL.ASYNC_JOB.timeout });

    await test.step('scan reached found in storage', async () => {
      const rows = await probe.pg<{ status: string }>(
        `SELECT status FROM simulate_agent_scan
          WHERE organization_id = $1 AND source->>'archive_artifact_id' = $2`,
        [actor.organizationId, sourceId]);
      expect(rows.map((r) => r.status)).toEqual(['found']);
    });

    let preflight: PreflightResponse | undefined;
    await test.step('name it and run preflight', async () => {
      const nameField = page.getByPlaceholder(NAME_PLACEHOLDER, { exact: true });
      await expect(nameField).toHaveValue(AGENT_SOURCE_NAME, { timeout: UI_READY });
      await nameField.fill(agentName);
      await expect(nameField).toHaveValue(agentName);
      const checked = page.waitForResponse(
        (r) => r.url().endsWith(PREFLIGHT_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Run preflight' }).click();
      const response = await checked;
      const body = await response.text();
      await testInfo.attach('preflight', { contentType: 'application/json', body });
      expect(response.status(), body).toBe(200);
      preflight = JSON.parse(body);
    }, { timeout: UI_READY });

    await test.step('preflight asks only for keys the code reads', async () => {
      expect(preflight?.ready_to_submit).toBe(true);
      const keys = preflight?.credentials.requirements.map((r) => r.environment_name);
      expect(keys).not.toContain(COMMENTED_KEY);
      await expect(page.getByText(COMMENTED_KEY)).toHaveCount(0);
    });

    await test.step('connect the agent', async () => {
      const connect = page.getByRole('button', { name: 'Connect agent' });
      await expect(connect).toBeEnabled({ timeout: UI_READY });
      await expect(page.getByPlaceholder(NAME_PLACEHOLDER, { exact: true })).toHaveValue(agentName);
      await connect.click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected\/[0-9a-f-]{36}/, { timeout: UI_READY });
      await expect(page.getByText(agentName, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('one agent definition with the minted name', async () => {
      const rows = await probe.pg<{ id: string }>(
        `SELECT id FROM simulate_agent_definition
          WHERE organization_id = $1 AND agent_name = $2 AND deleted = false`,
        [actor.organizationId, agentName]);
      expect(rows).toHaveLength(1);
      await testInfo.attach('connected-agent', { contentType: 'application/json', body: JSON.stringify(rows[0]) });
    });
  },
);

// frontend/src/api/simulate-environments/preflightChecks.js PREFLIGHT_REASON_COPY.language_unsupported.
const UNSUPPORTED_LANGUAGE_COPY =
  'We can build Python and Node.js agents; this repository uses an unsupported language.';

journeyTest.describe('static source preflight blocker (requires PLAT-2 flag)', () => {
  journeyTest.skip(
    process.env.E2E_STACK === 'standalone' || process.env.E2E_PREFLIGHT_SOURCE_INSPECTION !== '1',
    'requires distributed E2E stack with HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED=1 (PLAT-2)',
  );

  journeyTest(
    'AGENT-E2E-017: static source blocker for an unsupported Go repo surfaces in under 5 s and keeps Connect disabled',
    {
      tag: ['@flow'],
      annotation: flowAnnotation({
        id: 'AGENT-E2E-017',
        area: 'agents',
        userGoal:
          'A developer uploads an unsupported Go repository folder, runs preflight, and sees the static language_unsupported blocker in under 5 seconds with Connect disabled',
        steps: [
          'sign in through /auth/jwt/login',
          'open Agents from the sidebar and click New agent › Connect agents',
          'upload the Go-only agent fixture folder and proceed to preflight',
          'run preflight and assert the response returns with ready_to_submit false, elapsed_ms under 5000, and a language_unsupported block check',
          'see the unsupported-language blocker in the UI and Connect agent disabled',
        ],
        backendChecks: [
          'POST /simulate/api/harness-jobs/preflight/ returns 200 with ready_to_submit: false, elapsed_ms < 5000, and a block check whose reason_code is language_unsupported',
          'zero PG simulate_agent_definition rows are created for the blocked agent name in the actor org',
        ],
      }),
    },
    async ({ page, actor, probe }, testInfo) => {
      journeyTest.setTimeout(360_000);
      const blockedName = `e2e-go-blocked-${testInfo.workerIndex}-${Date.now().toString(36)}`;

      await journeyTest.step('sign in through the login page', async () => {
        await signInThroughPage(page, actor, { timeout: UI_READY });
      }, { timeout: UI_READY });

      await journeyTest.step('open Agents › New agent › Connect agents', async () => {
        const availabilityPromise = page.waitForResponse(
          (r) =>
            r.request().method() === 'GET' &&
            new URL(r.url()).pathname.endsWith(AVAILABILITY_PATH),
          { timeout: UI_READY },
        );
        await page
          .getByRole('navigation')
          .getByRole('link', { name: 'Agents', exact: true })
          .click();
        await expect(page).toHaveURL(/\/dashboard\/agents\/connected$/, { timeout: UI_READY });
        await availabilityPromise;
        await page.getByRole('button', { name: 'New agent', exact: true }).click();
        await page.getByRole('menuitem', { name: /Connect agents/i }).click();
        await expect(page).toHaveURL(/\/dashboard\/agents\/connect$/, { timeout: UI_READY });
      }, { timeout: UI_READY });

      await journeyTest.step('upload the Go fixture folder and continue to preflight', async () => {
        const uploaded = page.waitForResponse(
          (r) => r.url().endsWith(SOURCES_PATH) && r.request().method() === 'POST',
          { timeout: UI_READY },
        );
        await page.locator('input[type="file"][webkitdirectory]').setInputFiles(GO_AGENT_SOURCE_DIR);
        const response = await uploaded;
        expect(response.status()).toBe(201);
        const { source_id: sourceId } = (await response.json()) as { source_id: string };
        await testInfo.attach('seeded-go-source', {
          contentType: 'application/json',
          body: JSON.stringify({ sourceId, blockedName, organizationId: actor.organizationId }),
        });

        const nameField = page.getByPlaceholder(NAME_PLACEHOLDER, { exact: true });
        await expect(nameField).toBeVisible({ timeout: UI_READY });
        await nameField.fill(blockedName);
      }, { timeout: UI_READY + POLL.ASYNC_JOB.timeout });

      await journeyTest.step('static source blocker returns in under 5 s and keeps Connect disabled', async () => {
        const checked = page.waitForResponse(
          (r) => r.url().endsWith(PREFLIGHT_PATH) && r.request().method() === 'POST',
          { timeout: UI_READY },
        );
        await page.getByRole('button', { name: 'Run preflight' }).click();
        const response = await checked;
        const body = await response.text();
        await testInfo.attach('go-preflight', {
          contentType: 'application/json',
          body: JSON.stringify({ status: response.status(), body }),
        });
        expect(response.status(), body).toBe(200);

        const preflight = JSON.parse(body) as StaticPreflightResponse;
        expect(preflight.ready_to_submit).toBe(false);
        expect(typeof preflight.elapsed_ms).toBe('number');
        expect(preflight.elapsed_ms).toBeLessThan(STATIC_PREFLIGHT_BUDGET_MS);
        const languageBlock = (preflight.checks || []).find(
          (c) => c.status === 'block' && c.reason_code === 'language_unsupported',
        );
        expect(languageBlock).toBeDefined();
        const expectedCopy = languageBlock?.detail || UNSUPPORTED_LANGUAGE_COPY;

        await expect(page.getByText(expectedCopy, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText('Blocked', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByRole('button', { name: 'Connect agent' })).toBeDisabled();
      }, { timeout: UI_READY });

      await journeyTest.step('no agent definition row was created for the blocked repo', async () => {
        const rows = await probe.pg<{ id: string }>(
          `SELECT id FROM simulate_agent_definition
            WHERE organization_id = $1 AND agent_name = $2 AND deleted = false`,
          [actor.organizationId, blockedName],
        );
        expect(rows).toHaveLength(0);
      });
    },
  );
});
