import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedFailedReadingVersion } from './retry-read-logs.seed';

const UI_READY = 60_000;
// Distributed runs worker-reading against mock-daytona, which finishes a reading in ~200ms.
// Hold this version's reading command in flight while we inspect the live Logs drawer, then release it.
const DISTRIBUTED = process.env.E2E_STACK !== 'standalone';
// simulate/urls.py: agent-definitions/<agent_id>/versions/<version_id>/logs/ and .../retry/.
const versionLogsPath = (agentId: string, versionId: string) =>
  `/simulate/agent-definitions/${agentId}/versions/${versionId}/logs/`;
const retryPath = (agentId: string, versionId: string) =>
  `/simulate/agent-definitions/${agentId}/versions/${versionId}/retry/`;
// agents list toolbar (flows/agents/agent-unversioned-build-delete.spec.ts SEARCH_PLACEHOLDER).
const SEARCH_PLACEHOLDER = 'Search';
// agent-playground/connected/detail/AgentReadingState.jsx: the banner, its buttons and the drawer subtitle.
const READING_STATE = 'agent-reading-state';
const LIVE_SUBTITLE = 'Live while reading the agent';
// simulate/components/logs/LogsDrawer.jsx: the drawer's header hook and close button.
const DRAWER_HEADER = 'logs-drawer-header';
const CLOSE_LOGS = 'Close logs';
// sandbox_logs.py _reading_diagnostic_entries: the failed attempt's call budget line.
const OLD_CALLS = 'Model calls: 6 / 60';
// retry-read-logs.seed.ts: the failed reading's message.
const OLD_READING = 'Reading timed out: gateway answered 504';

type SandboxLogResponse = {
  sandbox_id: string;
  live: boolean;
  finished_at: string | null;
  error_count: number;
  steps: { entries: { message: string; detail?: string | null }[] }[];
};
type StoredRuntimeRow = {
  preflight_status: string;
  report_keys: string[];
  report: {
    source_scan?: unknown;
    reading?: { message?: string };
    _diagnostics?: { sandbox_id?: string };
  };
  preflighted_at: string;
};

const entryTexts = (log: SandboxLogResponse) =>
  log.steps.flatMap((step) => step.entries.map((entry) => `${entry.message} ${entry.detail ?? ''}`));

test('SIM-E2E-125: Retry read on a failed reading shows only the running attempt in the Logs drawer', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-125',
    area: 'simulate',
    userGoal: 'A developer whose agent version failed to be read clicks Retry read and opens Logs, and sees only the new attempt running, not the failed attempt\'s end time, metrics or error',
    steps: [
      'seed an Agents-page code agent whose version failed its reading an hour ago, with the old sandbox meta, call counts, error and a source scan on its report',
      'sign in, open Agents from the sidebar, search and open the agent',
      'open Logs from the failed reading banner and see the old attempt (start to end, Model calls)',
      'close the drawer and click Retry read',
      'verify the stored report kept source_scan and dropped the failed attempt\'s keys, with preflighted_at unchanged',
      'reopen Logs and see Running, start to now, no old end clock, no Model calls and no error',
    ],
    backendChecks: [
      'GET /simulate/agent-definitions/{id}/versions/{version}/logs/ before the retry is not live, names the old sandbox, has a finished_at and draws "Model calls: 6 / 60"',
      'POST /simulate/agent-definitions/{id}/versions/{version}/retry/ answers 202',
      'PG simulate_harness_agent_version_runtime keeps source_scan and preflighted_at after the retry, and no longer holds the failed reading or the old sandbox meta',
      'the same logs GET after the retry is live with finished_at null, not the old sandbox, no error entries, and no entry with "Model calls" or "504"',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(8 * UI_READY + 60_000);

  const seed = seedFailedReadingVersion({
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  await testInfo.attach('seeded', {
    contentType: 'application/json',
    body: JSON.stringify({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, ...seed }),
  });
  const logsPath = versionLogsPath(seed.agentDefinitionId, seed.agentVersionId);

  const readRuntime = async () => {
    const rows = await probe.pg<StoredRuntimeRow>(
      `SELECT preflight_status,
              ARRAY(SELECT jsonb_object_keys(preflight_report) ORDER BY 1) AS report_keys,
              preflight_report AS report,
              preflighted_at::text AS preflighted_at
         FROM simulate_harness_agent_version_runtime
        WHERE agent_version_id = $1 AND organization_id = $2`,
      [seed.agentVersionId, actor.organizationId],
    );
    expect(rows).toHaveLength(1);
    return rows[0];
  };

  const seededRuntime = await readRuntime();
  expect(seededRuntime.preflight_status).toBe('failed');
  expect(seededRuntime.report_keys).toEqual(['_diagnostics', 'error', 'reading', 'source_scan', 'step']);
  expect(seededRuntime.report.reading?.message).toBe(OLD_READING);

  await signInThroughPage(page, actor, { timeout: UI_READY });

  const banner = page.getByTestId(READING_STATE);
  const drawer = page.getByRole('presentation').filter({ has: page.getByTestId(DRAWER_HEADER) });
  const header = drawer.getByText(/→ (now|\d)/);

  const openLogs = async () => {
    const read = page.waitForResponse(
      (res) => res.request().method() === 'GET' && new URL(res.url()).pathname.endsWith(logsPath),
      { timeout: UI_READY },
    );
    await banner.getByRole('button', { name: 'Logs', exact: true }).click();
    const response = await read;
    expect(response.status()).toBe(200);
    return (await response.json()) as SandboxLogResponse;
  };

  await test.step('ui: open the agent from the Agents list', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(seed.agentName);
    const row = page.getByRole('row').filter({ hasText: seed.agentName });
    await row.getByText(seed.agentName, { exact: true }).click({ timeout: UI_READY });
    await expect(banner).toHaveText(new RegExp(`^Couldn't read ${seed.versionLabel}:`), { timeout: UI_READY });
  });

  await test.step('ui and api: the failed attempt\'s log shows its end and its metrics', async () => {
    const before = await openLogs();
    expect(before.live).toBe(false);
    expect(before.sandbox_id).toBe(seed.oldSandboxId);
    expect(before.finished_at).not.toBeNull();
    expect(entryTexts(before).some((text) => text.includes(OLD_CALLS))).toBe(true);
    await expect(header).toHaveText(/→ \d/, { timeout: UI_READY });
    await expect(drawer.getByText(OLD_CALLS).first()).toBeVisible({ timeout: UI_READY });
    await drawer.getByRole('button', { name: CLOSE_LOGS, exact: true }).click();
    await expect(drawer).toBeHidden({ timeout: UI_READY });
  });

  const setReadingHold = async (method: 'POST' | 'DELETE') => {
    if (!DISTRIBUTED) return;
    const response = await fetch(`${E2E.daytonaMockUrl}/reading-hold`, {
      method,
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ versionId: seed.agentVersionId }),
    });
    if (method === 'POST') expect(response.status).toBe(200);
  };

  await setReadingHold('POST');
  try {
    await test.step('ui: Retry read', async () => {
      const retried = page.waitForResponse(
        (res) => res.request().method() === 'POST'
          && new URL(res.url()).pathname.endsWith(retryPath(seed.agentDefinitionId, seed.agentVersionId)),
        { timeout: UI_READY },
      );
      await banner.getByRole('button', { name: 'Retry read', exact: true }).click();
      expect((await retried).status()).toBe(202);
      await expect(banner).toHaveText(/^(Checking|Reading|Storing the code of) v\d+/, { timeout: UI_READY });
    });

    await test.step('storage: the retry kept source_scan and preflighted_at and dropped the attempt keys', async () => {
      const stored = await readRuntime();
      expect(stored.report.source_scan).toEqual(seededRuntime.report.source_scan);
      expect(stored.report.reading?.message).not.toBe(OLD_READING);
      expect(stored.report._diagnostics?.sandbox_id).not.toBe(seed.oldSandboxId);
      expect(stored.preflighted_at).toBe(seededRuntime.preflighted_at);
    });

    await test.step('ui and api: the reopened log shows only the running attempt', async () => {
      const after = await openLogs();
      expect(after.live).toBe(true);
      expect(after.finished_at).toBeNull();
      expect(after.sandbox_id).not.toBe(seed.oldSandboxId);
      expect(after.error_count).toBe(0);
      expect(entryTexts(after).filter((text) => text.includes('Model calls') || text.includes('504'))).toEqual([]);

      await expect(drawer.getByText(LIVE_SUBTITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(drawer.getByText('Running', { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(header).toHaveText(/→ now/, { timeout: UI_READY });
      await expect(drawer.getByText(/→ \d/)).toHaveCount(0);
      await expect(drawer.getByText(/Model calls/)).toHaveCount(0);
      await expect(drawer.getByText(/504/)).toHaveCount(0);
      await expect(drawer.getByRole('button', { name: 'First error' })).toBeDisabled();
    });
  } finally {
    await setReadingHold('DELETE').catch(() => {});
  }
});
