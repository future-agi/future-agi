import type { Page } from '@playwright/test';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { expect, test } from '../../lib/fresh-actor';
import { POLL } from '../../lib/state-probe';

const ORG_CONFIG_ROUTE = '/dashboard/gateway/settings?tab=org-config';
const GUARDRAILS_ROUTE = '/dashboard/gateway/guardrails/configuration';
// AgentccGatewayViewSet.config and update_config; AgentccOrgConfigViewSet.
const CONFIG = '/agentcc/gateways/default/config/';
const SAVE = '/agentcc/gateways/default/update-config/';
const VERSIONS = '/agentcc/org-configs/';
const UPDATE_CONFIG = /\/agentcc\/gateways\/[^/]+\/update-config\/$/;
// The endpoint the gateway sends its request logs to (GatewayWebhookView).
const LOGS_WEBHOOK = '/agentcc/webhook/logs/';
const WEBHOOK_SECRET = process.env.AGENTCC_WEBHOOK_SECRET || 'e2e-agentcc-webhook-secret';
const DAYS = 30;
const OLD_LOG_DAYS = 40;
const UI_READY = 60_000;

type Active = { result: { id: string } };
type Config = { result: { log_retention: { days: number | null; deletes: boolean; oldest_log_at: string | null } } };

// An organization of its own: a number that deletes logs must not stand in the shared one.
test('GW-E2E-091: Log days that wait since the update delete nothing until the owner starts it, and no other save starts it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-091',
    area: 'gateway',
    userGoal: 'An owner whose number of days for gateway logs is from before the update reads that nothing is deleted by it, starts the deletion on purpose, and does not start it by saving something else',
    steps: [
      'put back a version of the settings that holds 30 days which nobody saved since, with a log of 40 days in the organization',
      'open the Security settings and read the note beside the number',
      'turn on Fail Open for guardrails and save',
      'tick the box in the note, save, and cancel the question',
      'save again and confirm the question',
      'open Guardrails, turn Fail Open off, clear the days meanwhile as another admin would, and save the guardrails',
    ],
    backendChecks: [
      'the settings answer says that the days delete nothing, also after the guardrails were saved and after the question was cancelled',
      'after the question was confirmed it says that they delete, and the save is stored with the days',
      'the guardrails save sends no days, and the days stay cleared with no save stored',
    ],
    browserChecks: [
      'the note names the days and the date of the oldest log, and the question says that deleted logs cannot be brought back',
      'after the save the field says that older logs are deleted every night',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(420_000);
  const name = `e2e-log-days-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const state = async () => (await actor.api.get<Config>(CONFIG)).result.log_retention;
  const storedSaves = async () =>
    (await probe.pg<{ request_log_days: number }>(
      'SELECT request_log_days FROM agentcc_saved_log_retention WHERE organization_id = $1',
      [actor.organizationId],
    )).map(row => row.request_log_days);
  const saveIn = async (tab: Page, press: () => Promise<void>) => {
    const answer = tab.waitForResponse(
      res => UPDATE_CONFIG.test(new URL(res.url()).pathname) && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await press();
    const response = await answer;
    expect(response.status(), await response.text()).toBe(200);
    return response.request().postDataJSON();
  };
  const switchFailOpen = async () => {
    await page.goto(GUARDRAILS_ROUTE);
    await page.getByRole('checkbox', { name: 'Fail Open' }).click({ timeout: UI_READY });
  };
  const saveGuardrails = () => saveIn(page, () => page.getByRole('button', { name: 'Save and activate', exact: true }).click());

  const key = (await actor.api.post<{ result: { gateway_key_id: string } }>('/agentcc/api-keys/', { name })).result;
  const oldest = new Date(Date.now() - OLD_LOG_DAYS * 86_400_000).toISOString();
  const gateway = await newBackendRequest();
  try {
    const delivered = await gateway.post(`${E2E.apiUrl}${LOGS_WEBHOOK}`, {
      headers: { 'X-Webhook-Secret': WEBHOOK_SECRET },
      data: { logs: [{
        request_id: name, auth_key_id: key.gateway_key_id, model: 'gpt-4o-mini', provider: 'openai', status_code: 200, latency_ms: 200,
        input_tokens: 10, output_tokens: 20, total_tokens: 30, cost: 0.01, timestamp: oldest, metadata: { org_id: actor.organizationId },
      }] },
    });
    expect(delivered.status(), await delivered.text()).toBe(200);
  } finally {
    await gateway.dispose();
  }
  await expect.poll(async () => (await state())?.oldest_log_at !== null, POLL.ASYNC_JOB).toBe(true);

  // As the update leaves it: the days stand in the active version, and nobody saved them since.
  await actor.api.post(SAVE, { privacy: { retention: { request_log_days: DAYS } } });
  const withDays = (await actor.api.get<Active>(`${VERSIONS}active/`)).result.id;
  await actor.api.post(SAVE, { privacy: { retention: { request_log_days: null } } });
  await actor.api.post(`${VERSIONS}${withDays}/activate/`, {});
  expect(await state()).toMatchObject({ days: DAYS, deletes: false });
  expect(await storedSaves()).toEqual([]);

  await switchFailOpen();
  expect(await saveGuardrails()).not.toHaveProperty('privacy');
  expect(await state()).toMatchObject({ days: DAYS, deletes: false });

  await page.goto(ORG_CONFIG_ROUTE);
  await page.getByRole('button', { name: 'Edit config', exact: true }).click({ timeout: UI_READY });
  const editor = page.getByRole('dialog', { name: 'Edit organization config' });
  await editor.getByRole('tab', { name: 'Security', exact: true }).click({ timeout: UI_READY });
  await expect(editor.getByText(`Nothing has been deleted by these ${DAYS} days so far. The oldest gateway log is from`)).toBeVisible({ timeout: UI_READY });
  await editor.getByRole('checkbox', { name: `When I save, start deleting logs older than ${DAYS} days` }).check();

  const question = page.getByRole('dialog', { name: `Delete gateway logs older than ${DAYS} days?` });
  await editor.getByRole('button', { name: 'Save and activate', exact: true }).click();
  await expect(question.getByText(/Deleted logs cannot be brought back\./)).toBeVisible({ timeout: UI_READY });
  await question.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(question).toHaveCount(0, { timeout: UI_READY });
  expect(await state()).toMatchObject({ days: DAYS, deletes: false });

  await editor.getByRole('button', { name: 'Save and activate', exact: true }).click();
  const sent = await saveIn(page, () => question.getByRole('button', { name: 'Save and delete logs', exact: true }).click());
  expect(sent.privacy).toEqual({ retention: { request_log_days: DAYS } });
  expect(await state()).toMatchObject({ days: DAYS, deletes: true });
  expect(await storedSaves()).toEqual([DAYS]);

  await switchFailOpen();
  await actor.api.post(SAVE, { privacy: { retention: { request_log_days: null } } });
  expect(await saveGuardrails()).not.toHaveProperty('privacy');
  expect(await state()).toMatchObject({ days: null, deletes: false });
  expect(await storedSaves()).toEqual([]);

  await actor.api.post(SAVE, { privacy: { retention: { request_log_days: DAYS * 100 } } });
  await page.goto(ORG_CONFIG_ROUTE);
  await page.getByRole('button', { name: 'Edit config', exact: true }).click({ timeout: UI_READY });
  await editor.getByRole('tab', { name: 'Security', exact: true }).click({ timeout: UI_READY });
  await expect(editor.getByText(`Gateway logs older than ${DAYS * 100} days are deleted every night.`)).toBeVisible({ timeout: UI_READY });
});
