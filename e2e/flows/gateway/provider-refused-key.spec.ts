import type { Route } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py: AgentccProviderCredentialViewSet and the gateway view set.
const CREDENTIALS = '/agentcc/provider-credentials/';
const FETCH_MODELS = '/agentcc/provider-credentials/fetch_models/';
const UPDATE_PROVIDER = '/agentcc/gateways/default/update-provider/';
const GATEWAY_CONFIG = '/agentcc/gateways/default/config/';
const UI_READY = 60_000;

type Provider = { models?: string[]; key_hint?: { fragment: string } };

test('GW-E2E-082: A provider key that the provider refuses does not silently replace the saved one', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-082',
    area: 'gateway',
    userGoal: 'A platform engineer who pastes a wrong provider key is told so and keeps the working key',
    steps: [
      'create a provider with a saved key and open its Edit dialog',
      'choose Update key, type a key that the provider refuses and a model by hand',
      'press Save changes before the provider has answered',
      'read the answer of the provider, then press Go back',
      'press Save changes again and choose Save this key anyway',
    ],
    backendChecks: [
      'after Go back the gateway config still shows the hint of the first key',
      'after Save this key anyway it shows the hint of the new key, and the models are kept with the typed one',
    ],
    browserChecks: [
      'the API key field says that the provider refused the key and that the saved key stays in use',
      'Save changes waits for the answer about the key and asks before anything is sent',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(300_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const provider = `e2e-refused-${suffix}`;
  const firstKey = `e2e-key-${suffix}-1111`;
  const refusedKey = `e2e-key-${suffix}-2222`;
  const model = `e2e-model-${suffix}`;
  const typedModel = `e2e-typed-${suffix}`;
  // A name that never resolves: nothing leaves the stack.
  const { id } = (await actor.api.post<{ result: { id: string } }>(CREDENTIALS, {
    provider_name: provider,
    credentials: { api_key: firstKey },
    base_url: `https://e2e-refused-${suffix}.invalid`,
    api_format: 'openai',
    models_list: [model],
  })).result;
  await testInfo.attach('provider-credential-id', { body: id, contentType: 'text/plain' });
  const saved = async () =>
    (await actor.api.get<{ result: { providers: Record<string, Provider> } }>(GATEWAY_CONFIG)).result.providers[provider];
  expect((await saved()).key_hint?.fragment).toMatch(/1111$/);

  // The stack has no provider that can refuse a key, so the browser gets the answer the API
  // gives for one (AgentccProviderCredentialViewSet.fetch_models). Every other call is real.
  let lookups = 0;
  let answer = () => {};
  const answered = new Promise<void>((resolve) => { answer = resolve; });
  await page.route(`**${FETCH_MODELS}`, async (route: Route) => {
    const body = route.request().postDataJSON() as { api_key?: string };
    if (body.api_key !== refusedKey) return route.fallback();
    lookups += 1;
    await answered;
    const message = 'Provider denied model lookup. Check the API key and permissions.';
    return route.fulfill({
      status: 502,
      json: { status: false, type: 'api_error', code: 'provider_auth_rejected', detail: message, message, error: message, result: message },
    });
  });
  let updates = 0;
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().endsWith(UPDATE_PROVIDER)) updates += 1;
  });

  await page.goto('/dashboard/gateway/providers/config');
  await page.getByRole('button', { name: `Edit provider ${provider}`, exact: true }).click({ timeout: UI_READY });
  const dialog = page.getByRole('dialog').filter({ has: page.getByLabel(/^Base URL/) });
  await expect(dialog.locator('.MuiAutocomplete-tag')).toHaveText([model], { timeout: UI_READY });
  await dialog.getByRole('button', { name: 'Update key' }).click();
  await dialog.getByLabel(/^API key/).fill(refusedKey);

  // A model typed by hand frees Save while the lookup is still open. Pressed now, it waits for
  // the answer about the key.
  const modelInput = dialog.getByRole('combobox', { name: 'Model ID', exact: true });
  await modelInput.fill(typedModel);
  await modelInput.press('Enter');
  const save = dialog.getByRole('button', { name: 'Save changes', exact: true });
  const question = page.getByRole('dialog').filter({ hasText: 'Replace the saved key with a refused one?' });
  await save.click();
  await expect(dialog.getByRole('button', { name: 'Checking the key...', exact: true })).toBeVisible();
  await expect.poll(() => lookups).toBeGreaterThan(0);
  await expect(question).toBeHidden();
  expect(updates).toBe(0);
  answer();
  await expect(question).toBeVisible();
  await question.getByRole('button', { name: 'Go back', exact: true }).click();
  await expect(question).toBeHidden();
  await expect(dialog.getByText('The provider refused this key.')).toContainText(
    'The saved key stays in use until you save a new one.', { timeout: UI_READY });
  expect(updates).toBe(0);
  expect((await saved()).key_hint?.fragment).toMatch(/1111$/);

  await save.click();
  const updated = page.waitForResponse((res) =>
    res.url().endsWith(UPDATE_PROVIDER) && res.request().method() === 'POST', { timeout: UI_READY });
  await question.getByRole('button', { name: 'Save this key anyway', exact: true }).click();
  expect((await updated).status()).toBe(200);
  await expect(dialog).toBeHidden({ timeout: UI_READY });
  const after = await saved();
  expect(after.key_hint?.fragment).toMatch(/2222$/);
  expect([...(after.models ?? [])].sort()).toEqual([model, typedModel].sort());
});
