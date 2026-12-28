import { request, type Page } from '@playwright/test';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { expect, test } from '../../lib/fresh-actor';
import { POLL } from '../../lib/state-probe';

const BUDGETS_ROUTE = '/dashboard/gateway/budgets';
const ORG_CONFIG_BUDGETS_ROUTE = '/dashboard/gateway/settings?tab=org-config&section=budgets';
// AgentccGatewayViewSet.config and update_config; AgentccOrgConfigViewSet.
const CONFIG = '/agentcc/gateways/default/config/';
const SAVE = '/agentcc/gateways/default/update-config/';
const VERSIONS = '/agentcc/org-configs/';
const UPDATE_CONFIG = /\/agentcc\/gateways\/[^/]+\/update-config\/$/;
// gateway.e2e.yaml's `openai` entry is the managed mock, as in GW-E2E-004.
const PROVIDER = 'openai';
// Less than one request to the mock costs.
const LIMIT = 0.000001;
const UI_READY = 60_000;

type Active = { result: { budgets: Record<string, unknown> } };
type Config = { result: { waiting_tag_budgets: string[] } };

// An organization of its own: its provider, its key and its limit stay out of the shared one.
test('GW-E2E-094: A tag budget from before the update refuses nothing until the owner lets it, and then it holds the tag of the header', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-094',
    area: 'gateway',
    userGoal: 'An owner whose tag budget is from before the update reads that it only counts, lets it block the requests with that tag, and sees them refused',
    steps: [
      'have a tag budget in the settings that nobody saved since the update',
      'send requests with the tag in the x-agentcc-tags header, past the limit',
      'open Budgets and read what the tag budget does',
      'open Org config, press the button beside the tag budget and save',
      'send the same request again, and one without the tag',
      'open Budgets again',
    ],
    backendChecks: [
      'the settings answer names the tag budget as waiting, and every request with the tag is answered',
      'the save sends the choice for that tag alone, and the tag is stored beside the settings, never inside a version of them',
      'after the save a request with the tag is refused as over budget, and one without it is answered',
    ],
    browserChecks: ['the row says that only tag:project is blocked before the save, and Blocks after it'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(420_000);
  const name = `e2e-tag-budget-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const tag = `project:${name}`;
  const waiting = async () => (await actor.api.get<Config>(CONFIG)).result.waiting_tag_budgets;
  const storedTags = async () =>
    (await probe.pg<{ tags: string[] }>(
      'SELECT tags FROM agentcc_held_request_tags WHERE organization_id = $1',
      [actor.organizationId],
    )).flatMap(row => row.tags);
  const chip = async (tab: Page, label: string) => {
    await tab.goto(BUDGETS_ROUTE);
    const row = tab.getByRole('row').filter({ hasText: `Tag ${tag}` });
    await expect(row.getByText(label, { exact: true })).toBeVisible({ timeout: UI_READY });
  };

  await actor.api.post('/agentcc/provider-credentials/', {
    provider_name: PROVIDER, credentials: { api_key: 'synthetic-local-only' }, api_format: 'openai', models_list: ['gpt-4o-mini'],
  });
  const key = (await actor.api.post<{ result: { key: string } }>('/agentcc/api-keys/', { name })).result.key;

  // As the update leaves it: the budget stands in the settings, and nothing says that
  // somebody saved it. The next save, of something else, sends that to the gateway.
  await actor.api.post(SAVE, { budgets: { enabled: true, tags: { [tag]: { limit: LIMIT } } } });
  await probe.pg('DELETE FROM agentcc_held_request_tags WHERE organization_id = $1', [actor.organizationId]);
  await actor.api.post(SAVE, { cache: { enabled: false } });
  expect(await waiting()).toEqual([tag]);
  expect(await storedTags()).toEqual([]);

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  try {
    const send = async (headers: Record<string, string>) => {
      const answer = await gateway.post('/v1/chat/completions', {
        headers: { Authorization: `Bearer ${key}`, ...headers },
        data: { model: `${PROVIDER}/gpt-4o-mini`, messages: [{ role: 'user', content: name }] },
      });
      return { status: answer.status(), text: await answer.text() };
    };
    const tagged = () => send({ 'x-agentcc-tags': tag });

    for (let i = 0; i < 3; i += 1) {
      const answer = await tagged();
      expect(answer.status, answer.text).toBe(200);
    }
    await chip(page, 'Blocks only tag:project');

    await page.goto(ORG_CONFIG_BUDGETS_ROUTE);
    const editor = page.getByRole('dialog', { name: 'Edit organization config' });
    await editor.getByRole('button', { name: /^Tag budgets/ }).click({ timeout: UI_READY });
    await editor.getByRole('button', { name: `Let ${tag} block all`, exact: true }).click({ timeout: UI_READY });
    const saved = page.waitForResponse(
      res => UPDATE_CONFIG.test(new URL(res.url()).pathname) && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await editor.getByRole('button', { name: 'Save and activate', exact: true }).click();
    const response = await saved;
    expect(response.status(), await response.text()).toBe(200);
    expect(response.request().postDataJSON().budgets.tags).toEqual({ [tag]: { request_tags: true } });

    expect(await waiting()).toEqual([]);
    expect(await storedTags()).toEqual([tag]);
    const { budgets } = (await actor.api.get<Active>(`${VERSIONS}active/`)).result;
    expect(budgets.tags).toEqual({ [tag]: { limit: LIMIT } });

    await expect.poll(async () => (await tagged()).status, POLL.ASYNC_JOB).toBe(429);
    expect((await tagged()).text).toContain(tag);
    const untagged = await send({});
    expect(untagged.status, untagged.text).toBe(200);
    await chip(page, 'Blocks');
  } finally {
    await gateway.dispose();
  }
});
