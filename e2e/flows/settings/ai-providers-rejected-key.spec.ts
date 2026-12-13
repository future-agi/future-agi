// A fresh org per run: this flow saves a TypeSafe key, which the worker-scoped
// actor must not carry (EVAL-E2E-011 and EVAL-E2E-013 expect no key).
import { test, expect } from '../../lib/fresh-actor';
import { flowAnnotation } from '../../lib/flow-meta';
import { markProviderKeyRejected } from '../../lib/provider-key-rejection';

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

// routes/sections/dashboard.jsx settingsRoute "ai-providers"; AIProviders.jsx
// reads ?provider= and lists only that provider's card. The banner takes the
// unsearched list, so the search cannot hide it.
const PAGE = '/dashboard/settings/ai-providers';
const PROVIDER = 'typesafe';
// src/utils/axios.js endpoints.develop.apiKey.status / .create / .update.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only; any other is refused.
const TYPESAFE_KEY = 'e2e-decision-typesafe-key';
// sections/settings/ai-providers/ProviderKeyAuthBanner.jsx: each alert's title
// is `<display name> rejected the saved API key`; the time is in the line below.
const REJECTED = 'rejected the saved API key';

interface ProviderStatus {
  provider: string; display_name: string; has_key: boolean; masked_key: string | null;
  auth_failed_at: string | null;
}
interface StatusEnvelope { result: { providers: ProviderStatus[] } }

test('SET-E2E-008: a saved provider key the provider rejected shows a banner on AI Providers until the key is replaced', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-008', area: 'settings',
    userGoal: 'Learn on AI Providers that the provider rejected my saved TypeSafe key, replace the key, and see the warning go away',
    steps: [
      'save a TypeSafe API key through POST /model-hub/api-keys/',
      'the provider rejects the saved key (seeded in Postgres: the mock provider accepts it)',
      'open AI Providers on the TypeSafe card',
      'see one banner saying TypeSafe rejected the saved API key',
      'edit the TypeSafe key, enter the API key again and save it',
      'see the banner disappear',
    ],
    backendChecks: [
      'POST /model-hub/api-keys/ saves the key and GET /model-hub/develops/provider-status/ then lists typesafe with has_key true and auth_failed_at null',
      'PG model_hub_apikey: the actor org\'s one live typesafe row is marked rejected (auth_failed_at, auth_error_class, auth_failure_count 1) through a scoped UPDATE that must change exactly one row',
      'GET /model-hub/develops/provider-status/ reports that auth_failed_at for typesafe and does not contain the saved key',
      'after the UI save, provider-status reports typesafe auth_failed_at null and PG model_hub_apikey holds exactly one live typesafe row with auth_failed_at, auth_error_class and auth_failure_count null',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Navigation + 8 browser waits of UI_READY each can pass the 120 s default.
  test.setTimeout(240_000);

  const typesafeStatus = async () => {
    const body = await actor.api.get<StatusEnvelope>(PROVIDER_STATUS);
    return { body, rows: body.result.providers.filter(p => p.provider === PROVIDER) };
  };

  const before = await typesafeStatus();
  expect(before.rows).toHaveLength(1);
  expect(before.rows[0].has_key).toBe(false);
  // The name the cards and the banner show, from the API rather than a guess at its casing.
  const typesafeName = before.rows[0].display_name;
  expect(typesafeName).not.toBe('');

  const banner = page.getByRole('alert').filter({ hasText: `${typesafeName} ${REJECTED}` });
  const anyRejection = page.getByRole('alert').filter({ hasText: REJECTED });

  await test.step('API: save the TypeSafe key; the provider has not rejected it', async () => {
    await actor.api.post(API_KEYS, { provider: PROVIDER, key: TYPESAFE_KEY, has_key: false });
    const after = await typesafeStatus();
    expect(after.rows).toEqual([expect.objectContaining({ provider: PROVIDER, has_key: true, auth_failed_at: null })]);
  });

  const failedAt = await test.step('storage: the provider rejects the saved key (seeded)',
    async () => markProviderKeyRejected(actor.organizationId, PROVIDER));

  await test.step('API: provider-status reports the rejection and no key material', async () => {
    const rejected = await typesafeStatus();
    expect(rejected.rows).toEqual([expect.objectContaining({ provider: PROVIDER, has_key: true })]);
    const reported = rejected.rows[0].auth_failed_at;
    expect(reported).not.toBeNull();
    const reportedMs = Date.parse(reported as string);
    expect(Number.isNaN(reportedMs)).toBe(false);
    // Both sides are compared at millisecond resolution; 1 ms allows for rounding.
    expect(Math.abs(reportedMs - failedAt.getTime())).toBeLessThanOrEqual(1);
    expect(JSON.stringify(rejected.body)).not.toContain(TYPESAFE_KEY);
    // No stored key field either (model_hub_apikey key / config_json), in any encoding.
    expect(rejected.body.result.providers.filter(p => 'key' in p || 'config_json' in p)).toEqual([]);
    await testInfo.attach('rejected-key', { contentType: 'application/json',
      body: JSON.stringify({ organizationId: actor.organizationId, typesafeName,
        storedFailedAt: failedAt.toISOString(), reportedFailedAt: reported }) });
  });

  await test.step('UI: AI Providers shows one banner naming the provider', async () => {
    await page.goto(`${PAGE}?provider=${PROVIDER}`, { waitUntil: 'domcontentloaded' });
    await ui(banner).toBeVisible();
    // Exactly one rejection banner: only the TypeSafe key was marked rejected.
    await ui(anyRejection).toHaveCount(1);
  });

  await test.step('UI + API: replace the key and the banner goes away', async () => {
    // KeyCard: a saved key's field is read-only until its edit action
    // (ConfigureKeys/Actions.jsx "Edit key" icon button). The field's own
    // "Show API key" toggle also has "API Key" in its name, so the field is
    // found by its exact label.
    const card = page.locator('form').filter({ has: page.getByText(typesafeName, { exact: true }) });
    await ui(card).toHaveCount(1);
    const keyField = card.getByLabel('API Key', { exact: true });
    await ui(keyField).toBeDisabled();
    await card.getByRole('button', { name: 'Edit key', exact: true }).click();
    await ui(keyField).toBeEnabled();

    // KeyCard posts a replaced key to the same endpoint (endpoints.develop.apiKey.update).
    const saved = page.waitForResponse(r => new URL(r.url()).pathname === API_KEYS
      && r.request().method() === 'POST', { timeout: UI_READY });
    await keyField.fill(TYPESAFE_KEY);
    await card.getByRole('button', { name: 'save' }).click();
    expect((await saved).status()).toBeLessThan(300);

    await ui(banner).toHaveCount(0);
    await ui(anyRejection).toHaveCount(0);
    const replaced = await typesafeStatus();
    expect(replaced.rows).toEqual([expect.objectContaining({ provider: PROVIDER, has_key: true, auth_failed_at: null })]);
  });

  await test.step('storage: the replaced key is one live row with no failure state', async () => {
    const rows = await probe.pg<{ auth_failed_at: Date | null; auth_error_class: string | null; auth_failure_count: number | null }>(
      `SELECT auth_failed_at, auth_error_class, auth_failure_count FROM model_hub_apikey
        WHERE organization_id = $1 AND provider = $2 AND deleted = false`,
      [actor.organizationId, PROVIDER]);
    expect(rows).toEqual([{ auth_failed_at: null, auth_error_class: null, auth_failure_count: null }]);
  });
});
