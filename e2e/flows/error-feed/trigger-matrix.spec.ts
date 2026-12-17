import { request } from '@playwright/test';
// Error Feed is Enterprise-only: the licensed customer's org may use it (lib/licensed-customer.ts).
import { test, expect } from '../../lib/licensed-customer';
import { ApiClient } from '../../lib/api-client';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

test.skip(process.env.E2E_STACK === 'standalone', 'Slack fixture image is available in the distributed E2E stack');

// Pinned from frontend/src/pages/dashboard/error-feed/ErrorFeedAlerts.jsx and
// futureagi/tracer/views/alerts.py.
const ALERTS_PATH = '/tracer/alerts/';
const ISSUE_SEED_PATH = '/tracer/e2e/feed-issue/';
const SLACK_INSTALL_PATH = '/integrations/slack/install/';
const UI_READY = 60_000;

interface Install { result: { authorization_url: string } }
interface Rule { id: string; name: string; trigger_type: string; occurrence_threshold?: number | null;
  severity_threshold?: string | null; filters: { issue_groups: string[] } }
interface AlertList { result: { alerts: Rule[] } }
interface SeededIssue { issue_id: string; cluster_id: string }

const cases = [
  { trigger: 'new_issue', label: 'A new issue is created' },
  { trigger: 'severity_reached', label: 'Severity reaches a level' },
  { trigger: 'escalating', label: 'Issue status changes to escalating' },
  { trigger: 'occurrences_crossed', label: 'Occurrence count crosses a threshold' },
] as const;

test('ERR-E2E-002: every issue trigger sends only after its selected transition', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ERR-E2E-002', area: 'error-feed',
    userGoal: 'A developer chooses each issue trigger and receives a Slack alert when its condition occurs',
    steps: [
      'connect a test Slack workspace and create an Error Feed project',
      'create a rule in the UI for each issue trigger with a distinct issue-group filter',
      'create and update issues through the test-only issue API to exercise each transition',
      'confirm each selected transition posts exactly one message to Slack',
    ],
    backendChecks: [
      'the alert API persists all four selected triggers and issue-group filters',
      'each matching transition creates a sent delivery for its rule',
      'the mock Slack API receives one message for each matched issue',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(720_000);
  page.setDefaultTimeout(UI_READY);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-err2-${suffix}`;
  const trace = await sendTrace(req, {
    collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
    secretKey: actor.secretKey, projectName, rootName: `e2e.root-${suffix}`,
  });
  await testInfo.attach('seeded-trace', { body: JSON.stringify(trace), contentType: 'application/json' });
  await expect.poll(async () => {
    const rows = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
      [projectName, actor.organizationId],
    );
    return rows[0]?.id;
  }, POLL.SPAN_VISIBLE).not.toBeUndefined();
  const project = (await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [projectName, actor.organizationId],
  ))[0];

  // API seeding uses SlackInstallSerializer's empty body; the browser flow
  // under test here is the When/If/Then builder, not the OAuth consent page.
  // The callback must present the cookie the install sets, so both legs use req's jar.
  const installer = new ApiClient(req, E2E.apiUrl).withAuth(actor.tokens, actor.organizationId, actor.workspaceId);
  const install = await installer.post<Install>(SLACK_INSTALL_PATH, {});
  const callback = await req.get(install.result.authorization_url);
  expect(callback.ok()).toBeTruthy();

  // Select one option from a single-select combobox, assert the visible value
  // committed, and wait for its menu listbox (including hidden copies) to
  // detach so its closing backdrop cannot intercept the next control.
  const selectSingle = async (label: string, option: string, exact = false) => {
    const combo = page.getByRole('combobox', { name: label, exact });
    await combo.click();
    await page.getByRole('option', { name: option }).click();
    await expect(combo).toHaveText(option);
    await expect(
      page.getByRole('listbox', { name: label, exact, includeHidden: true }),
    ).toHaveCount(0);
  };

  for (const [index, item] of cases.entries()) {
    const ruleName = `e2e-${item.trigger}-${suffix}`;
    const group = `E2EGroup${index}${suffix}`;
    const issueTitle = `e2e-${item.trigger}-issue-${suffix}`;
    await test.step(`UI: configure ${item.trigger}`, async () => {
      await page.goto('/dashboard/error-feed/alerts', { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: 'Create alert' }).first().click();
      await page.getByRole('textbox', { name: 'Rule name' }).fill(ruleName);
      await selectSingle('Project', projectName);
      await selectSingle('Issue event', item.label);
      if (item.trigger === 'severity_reached') {
        await selectSingle('Severity', 'High', true);
      }
      if (item.trigger === 'occurrences_crossed') {
        await page.getByRole('spinbutton', { name: 'Occurrence threshold' }).fill('7');
      }
      await page.getByRole('combobox', { name: 'Issue groups' }).fill(group);
      await page.getByRole('combobox', { name: 'Issue groups' }).press('Enter');
      await selectSingle('Slack workspace', 'E2E Slack Workspace');
      await page.getByRole('combobox', { name: 'Channel' }).fill('e2e-alerts');
      await page.getByRole('option', { name: '#e2e-alerts' }).click();
      await page.getByRole('button', { name: 'Create alert' }).last().click();
      await expect(page.getByText(ruleName, { exact: true })).toBeVisible({ timeout: UI_READY });
    });

    const alerts = await actor.api.get<AlertList>(ALERTS_PATH, { kind: 'error_feed' });
    const saved = alerts.result.alerts.find((rule) => rule.name === ruleName);
    expect(saved?.trigger_type).toBe(item.trigger);
    expect(saved?.filters.issue_groups).toEqual([group]);
    if (item.trigger === 'occurrences_crossed') expect(saved?.occurrence_threshold).toBe(7);
    if (item.trigger === 'severity_reached') expect(saved?.severity_threshold).toBe('high');
    await testInfo.attach(`rule-${item.trigger}`, { body: JSON.stringify(saved), contentType: 'application/json' });

    const initial = await actor.api.post<SeededIssue>(ISSUE_SEED_PATH, {
      project_id: project.id, title: issueTitle, issue_group: group,
      source: 'scanner', status: 'for_review', severity: 'low', occurrences: 1,
    });
    if (item.trigger === 'severity_reached') {
      await actor.api.post(ISSUE_SEED_PATH, { project_id: project.id, issue_id: initial.issue_id, severity: 'high' });
    } else if (item.trigger === 'escalating') {
      await actor.api.post(ISSUE_SEED_PATH, { project_id: project.id, issue_id: initial.issue_id, status: 'escalating' });
    } else if (item.trigger === 'occurrences_crossed') {
      await actor.api.post(ISSUE_SEED_PATH, { project_id: project.id, issue_id: initial.issue_id, occurrences: 7 });
    }
    await testInfo.attach(`issue-${item.trigger}`, { body: JSON.stringify(initial), contentType: 'application/json' });

    await test.step(`delivery: ${item.trigger}`, async () => {
      await expect.poll(async () => {
        const rows = await probe.pg<{ status: string }>(
          'SELECT status FROM tracer_error_feed_alert_delivery WHERE rule_id = $1 AND cluster_id = $2',
          [saved!.id, initial.issue_id],
        );
        return rows.map((row) => row.status);
      }, POLL.ASYNC_JOB).toEqual(['sent']);
      const response = await req.get(`${E2E.slackMockUrl}/messages`);
      const body = await response.json() as { messages: { text: string }[] };
      expect(body.messages.filter((message) => message.text.includes(issueTitle))).toHaveLength(1);
    });
  }
  await req.dispose();
});
