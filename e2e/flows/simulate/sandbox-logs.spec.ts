import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor, type TestActor } from '../../lib/provisioning';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - Live 5 s polling cadence, ANSI/secret redaction, zip-bomb defense, multi-trial isolation,
//   turn_error_markers correlation, coding-agent key refusal (403), and verify-run / soft-delete 404s:
//   futureagi/simulate/tests/test_sandbox_logs.py.
// - LogViewer keyboard/search/level/source filter interactions, slowest-step highlighting, and
//   BuildStrip / BuildStoppedStrip / PreflightStatus / FoundAgents / EpochMoreMenu / FixFinishedView
//   excerpt wiring:
//   frontend/src/sections/simulate/components/logs/__tests__/LogViewer.test.jsx and
//   frontend/src/sections/simulate/environments/workspace/__tests__/SandboxLogsWiring.test.jsx.
//   The isolated E2E stack runs no builder or simulation sandbox, so this flow verifies the real
//   end-to-end UI + API wiring across the environment build-log drawer, run Logs tab, trial
//   Agent logs tab, download attachment headers, query validation, and tenant isolation.

// One browser action's first-paint budget (see e2e/README.md "UI_READY").
const UI_READY = 60_000;

// Pinned from futureagi/simulate/urls.py, views/sandbox_logs.py, views/harness_environment.py,
// views/harness_job.py, and frontend/src/utils/axios.js (endpoints.sandboxLogs).
const envLogsPath = (id: string) => `/simulate/api/harness-environments/${id}/logs/`;
const jobLogsPath = (id: string) => `/simulate/api/harness-jobs/${id}/logs/`;
const runLogsPath = (id: string) => `/simulate/v3/test-executions/${id}/sandbox-logs/`;
const callLogsPath = (id: string) => `/simulate/v3/call-executions/${id}/sandbox-logs/`;
const scanLogsPath = (id: string) => `/simulate/agents/scan/${id}/logs/`;
const versionLogsPath = (agentId: string, versionId: string) =>
  `/simulate/agent-definitions/${agentId}/versions/${versionId}/logs/`;

// Pinned from frontend/src/sections/simulate/environments/workspace/EnvironmentWorkspace.jsx,
// ForkMenu.jsx, RunLogsTab.jsx, AgentLogsPane.jsx, and components/logs/LogViewer.jsx.
const BUILD_LOG_SUBTITLE = 'The last build of this environment';
const BUILD_LOG_HINT = 'What the last build ran';
const NO_SANDBOX_COPY = 'This run did not use a sandbox.';
const LOAD_ERROR_COPY = 'Could not load sandbox logs. Try again.';
const VAPI_RUN_HOST_COPY =
  'Your agent runs on Vapi. Its own logs stay there; this covers the worlds and every call to it.';
const VAPI_TRIAL_HOST_COPY = 'Its own logs stay in Vapi.';

interface SandboxLogEntry {
  id: string;
  ts: string;
  ts_ms: number | null;
  level: string;
  source: string;
  message: string;
}

interface SandboxLogStep {
  id: string;
  name: string;
  summary: string;
  status: string;
  error_count: number;
  warning_count: number;
  entries: SandboxLogEntry[];
}

interface SandboxLogResponse {
  sandbox_id: string;
  scope: string;
  title: string;
  available: boolean;
  unavailable_reason: string | null;
  live: boolean;
  outcome: string;
  status_line: string;
  cpu: number | null;
  memory_gb: number | null;
  kept_days: number;
  error_count: number;
  warning_count: number;
  host: { kind: string; label: string; where: string } | null;
  truncated: boolean;
  total_entries: number;
  returned_entries: number;
  next_cursor: number | null;
  steps: SandboxLogStep[];
}

const authHeaders = (actor: TestActor) => ({
  Authorization: `Bearer ${actor.tokens.access}`,
  'X-Organization-Id': actor.organizationId,
  'X-Workspace-Id': actor.workspaceId,
});

test(
  'SIM-E2E-079: Sandbox logs open from the environment workspace and run detail, download cleanly, and enforce tenant isolation',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-079',
      area: 'simulate',
      userGoal:
        'A developer inspects build logs from an environment\'s More actions menu, opens the Run detail Logs tab and trial Agent logs tab without server errors, and downloads or queries sandbox logs through the API with strict tenant isolation',
      steps: [
        'seed a built harness environment with one finished run and trial (e2e/lib/harness_environment_seed.py)',
        'open the environment workspace and click More actions -> Build log',
        'inspect the rendered build log drawer and close it',
        'open the run detail page and switch to the Logs tab',
        'open the trial drawer and switch to the Agent logs tab',
        'verify the sandbox log JSON contract, ?download=text and ?download=json attachment headers, and invalid query rejection through the API',
        'verify 404 responses on nonexistent UUIDs and cross-organization requests',
      ],
      browserChecks: [
        'More actions menu shows Build log with "What the last build ran" and opens LogsDrawer while fetching GET /simulate/api/harness-environments/<id>/logs/ (200 OK)',
        'LogsDrawer renders the build log toolbar (Search the log, Download, disabled First error) and the seeded Stage 1 step with its Completed stage_1 entry, with zero error alerts',
        'Run detail Logs tab calls GET /simulate/v3/test-executions/<id>/sandbox-logs/ (200 OK), shows the Vapi host explanation line and All scenarios filter, and renders the honest "This run did not use a sandbox." state',
        'Trial drawer Agent logs tab calls GET /simulate/v3/call-executions/<id>/sandbox-logs/ (200 OK) and renders the Vapi host note with "This run did not use a sandbox."',
        'zero HTTP 5xx responses occur during the browser flow',
      ],
      backendChecks: [
        'GET /simulate/api/harness-environments/<id>/logs/ and /simulate/api/harness-jobs/<id>/logs/ return 200 OK with normalized build-scope steps and runtime resources',
        'GET /simulate/v3/test-executions/<id>/sandbox-logs/ and /simulate/v3/call-executions/<id>/sandbox-logs/ return 200 OK with honest unavailable metadata and Vapi host info',
        '?download=text and ?download=json return 200 OK with attachment Content-Disposition, X-Content-Type-Options: nosniff, and valid plain-text / JSON bodies',
        'invalid level filter returns 400 Bad Request',
        'nonexistent UUIDs and another organization\'s actor both receive 404 across sandbox log endpoints',
      ],
    }),
  },
  async ({ page, actor, request }, testInfo) => {
    // Seeding (60 s) + three UI_READY browser steps + API & second-actor checks + headroom.
    test.setTimeout(360_000);

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 1,
      trial: true,
    });
    expect(seed.runTestId).toBeTruthy();
    expect(seed.testExecutionId).toBeTruthy();
    expect(seed.callExecutionId).toBeTruthy();
    const runTestId = seed.runTestId!;
    const testExecutionId = seed.testExecutionId!;
    const callExecutionId = seed.callExecutionId!;

    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        ...seed,
      }),
    });

    const serverErrors: string[] = [];
    page.on('response', (res) => {
      if (res.status() >= 500) {
        serverErrors.push(`${res.status()} ${res.request().method()} ${res.url()}`);
      }
    });

    const envLogEndpoint = envLogsPath(seed.environmentId);
    const runLogEndpoint = runLogsPath(testExecutionId);
    const callLogEndpoint = callLogsPath(callExecutionId);

    await test.step(
      'ui: Environment workspace More actions -> Build log opens LogsDrawer and fetches build logs',
      async () => {
        await page.goto(`/dashboard/simulate/environments/${seed.environmentId}`);

        const moreActions = page.getByRole('button', { name: 'More actions', exact: true });
        await expect(moreActions).toBeVisible({ timeout: UI_READY });
        await moreActions.click();

        const buildLogItem = page.getByRole('menuitem', { name: /Build log/ });
        await expect(buildLogItem).toBeVisible({ timeout: UI_READY });
        await expect(buildLogItem).toContainText(BUILD_LOG_HINT);

        const [logsRes] = await Promise.all([
          page.waitForResponse(
            (res) =>
              res.request().method() === 'GET' &&
              new URL(res.url()).pathname.endsWith(envLogEndpoint),
            { timeout: UI_READY },
          ),
          buildLogItem.click(),
        ]);
        expect(logsRes.status()).toBe(200);
        const body = (await logsRes.json()) as SandboxLogResponse;
        expect(body.scope).toBe('build');
        expect(body.available).toBe(true);
        expect(body.live).toBe(false);
        expect(body.steps.length).toBeGreaterThanOrEqual(1);

        await expect(page.getByText(BUILD_LOG_SUBTITLE, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByPlaceholder('Search the log')).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByRole('button', { name: 'Download', exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(
          page.getByRole('button', { name: 'First error', exact: true }),
        ).toBeDisabled();
        await expect(page.getByText('Stage 1', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.locator('[data-line-id]').getByText('Completed stage_1')).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(LOAD_ERROR_COPY)).toHaveCount(0);

        await page.getByRole('button', { name: 'Close logs', exact: true }).click();
        await expect(page.getByText(BUILD_LOG_SUBTITLE, { exact: true })).toHaveCount(0, {
          timeout: UI_READY,
        });
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: Run detail Logs tab renders LogViewer and calls GET /simulate/v3/test-executions/<id>/sandbox-logs/',
      async () => {
        await page.goto(
          `/dashboard/simulate/environments/${seed.environmentId}/runs/${runTestId}/${testExecutionId}`,
        );

        const logsTab = page.getByRole('tab', { name: 'Logs', exact: true });
        await expect(logsTab).toBeVisible({ timeout: UI_READY });

        const [runLogsRes] = await Promise.all([
          page.waitForResponse(
            (res) =>
              res.request().method() === 'GET' &&
              new URL(res.url()).pathname.endsWith(runLogEndpoint),
            { timeout: UI_READY },
          ),
          logsTab.click(),
        ]);
        expect(runLogsRes.status()).toBe(200);
        const body = (await runLogsRes.json()) as SandboxLogResponse;
        expect(body.scope).toBe('run');
        expect(body.available).toBe(false);
        expect(body.unavailable_reason).toBe('no_sandbox_job');
        expect(body.live).toBe(false);
        expect(body.steps).toEqual([]);

        await expect(page.getByText(VAPI_RUN_HOST_COPY, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText('All scenarios', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(NO_SANDBOX_COPY, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(LOAD_ERROR_COPY)).toHaveCount(0);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: Trial detail Agent logs tab calls GET /simulate/v3/call-executions/<id>/sandbox-logs/',
      async () => {
        await page.goto(
          `/dashboard/simulate/environments/${seed.environmentId}/runs/${runTestId}/${testExecutionId}?rowId=${callExecutionId}`,
        );

        const agentLogsTab = page.getByRole('tab', { name: 'Agent logs', exact: true });
        await expect(agentLogsTab).toBeVisible({ timeout: UI_READY });

        const [callLogsRes] = await Promise.all([
          page.waitForResponse(
            (res) =>
              res.request().method() === 'GET' &&
              new URL(res.url()).pathname.endsWith(callLogEndpoint),
            { timeout: UI_READY },
          ),
          agentLogsTab.click(),
        ]);
        expect(callLogsRes.status()).toBe(200);
        const body = (await callLogsRes.json()) as SandboxLogResponse;
        expect(body.scope).toBe('trial');
        expect(body.available).toBe(false);
        expect(body.unavailable_reason).toBe('no_sandbox_logs');

        await expect(page.getByText(VAPI_TRIAL_HOST_COPY, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(NO_SANDBOX_COPY, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(LOAD_ERROR_COPY)).toHaveCount(0);
        expect(serverErrors).toEqual([]);
      },
      { timeout: UI_READY },
    );

    await test.step('api: contract, download headers (?download=text & ?download=json), and query validation', async () => {
      const envLogs = await actor.api.get<SandboxLogResponse>(envLogEndpoint);
      expect(envLogs.scope).toBe('build');
      expect(envLogs.available).toBe(true);
      expect(envLogs.outcome).toBe('passed');
      expect(envLogs.cpu).toBe(4);
      expect(envLogs.memory_gb).toBe(8);
      expect(envLogs.kept_days).toBeGreaterThanOrEqual(1);
      expect(envLogs.error_count).toBe(0);
      expect(envLogs.warning_count).toBe(0);
      expect(envLogs.total_entries).toBeGreaterThanOrEqual(1);
      expect(envLogs.returned_entries).toBeGreaterThanOrEqual(1);
      expect(envLogs.steps[0]?.name).toBe('Stage 1');
      expect(envLogs.steps[0]?.entries[0]?.message).toContain('Completed stage_1');

      const jobLogs = await actor.api.get<SandboxLogResponse>(jobLogsPath(seed.environmentId));
      expect(jobLogs.scope).toBe('build');
      expect(jobLogs.available).toBe(true);
      expect(jobLogs.steps.length).toBeGreaterThanOrEqual(1);

      const runLogs = await actor.api.get<SandboxLogResponse>(runLogEndpoint);
      expect(runLogs.scope).toBe('run');
      expect(runLogs.available).toBe(false);
      expect(runLogs.unavailable_reason).toBe('no_sandbox_job');
      expect(runLogs.host).toEqual({ kind: 'platform', label: 'Vapi', where: '' });

      const callLogs = await actor.api.get<SandboxLogResponse>(callLogEndpoint);
      expect(callLogs.scope).toBe('trial');
      expect(callLogs.available).toBe(false);
      expect(callLogs.unavailable_reason).toBe('no_sandbox_logs');

      const headers = authHeaders(actor);
      const envTextDl = await request.get(`${E2E.apiUrl}${envLogEndpoint}`, {
        headers,
        params: { download: 'text' },
      });
      expect(envTextDl.status()).toBe(200);
      expect(envTextDl.headers()['content-type']).toMatch(/^text\/plain\b/);
      expect(envTextDl.headers()['content-disposition']).toBe(
        `attachment; filename="environment-${seed.environmentId}.log"`,
      );
      expect(envTextDl.headers()['x-content-type-options']).toBe('nosniff');
      const envTextBody = await envTextDl.text();
      expect(envTextBody).toContain('## Stage 1 (done)');
      expect(envTextBody).toContain('Completed stage_1');

      const envJsonDl = await request.get(`${E2E.apiUrl}${envLogEndpoint}`, {
        headers,
        params: { download: 'json' },
      });
      expect(envJsonDl.status()).toBe(200);
      expect(envJsonDl.headers()['content-type']).toMatch(/^application\/json\b/);
      expect(envJsonDl.headers()['content-disposition']).toBe(
        `attachment; filename="environment-${seed.environmentId}.json"`,
      );
      expect(envJsonDl.headers()['x-content-type-options']).toBe('nosniff');
      const envJsonBody = JSON.parse(await envJsonDl.text()) as SandboxLogResponse;
      expect(envJsonBody.scope).toBe('build');
      expect(envJsonBody.steps[0]?.name).toBe('Stage 1');

      const runTextDl = await request.get(`${E2E.apiUrl}${runLogEndpoint}`, {
        headers,
        params: { download: 'text' },
      });
      expect(runTextDl.status()).toBe(200);
      expect(runTextDl.headers()['content-type']).toMatch(/^text\/plain\b/);
      expect(runTextDl.headers()['content-disposition']).toBe(
        `attachment; filename="run-${testExecutionId}.log"`,
      );
      expect(runTextDl.headers()['x-content-type-options']).toBe('nosniff');

      const invalidLevel = await actor.api.request('get', envLogEndpoint, {
        params: { level: 'not_a_level' },
      });
      expect(invalidLevel.status).toBe(400);
    });

    await test.step('api: 404 on nonexistent UUIDs and cross-organization isolation', async () => {
      const missingId = randomUUID();
      const missingVersionId = randomUUID();
      const missingPaths = [
        envLogsPath(missingId),
        jobLogsPath(missingId),
        runLogsPath(missingId),
        callLogsPath(missingId),
        scanLogsPath(missingId),
        versionLogsPath(missingId, missingVersionId),
      ];
      for (const path of missingPaths) {
        const res = await actor.api.request('get', path);
        expect(res.status, `expected 404 for nonexistent ${path}`).toBe(404);
      }

      const otherActor = await provisionActor(request, 'sim58-other');
      const ownedPaths = [
        envLogEndpoint,
        jobLogsPath(seed.environmentId),
        runLogEndpoint,
        callLogEndpoint,
      ];
      for (const path of ownedPaths) {
        const res = await otherActor.api.request('get', path);
        expect(res.status, `expected cross-org 404 for ${path}`).toBe(404);
      }
    });
  },
);
