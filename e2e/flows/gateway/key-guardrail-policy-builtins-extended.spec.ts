import { test, expect } from '../../lib/fresh-actor';
import {
  BUILTIN_CASES,
  POLICIES,
  POLICIES_ROUTE,
  PROVIDER,
  UI_READY,
  blockExternalTraffic,
  capturePolicyScreenshot,
  savePolicy,
  type CreatedKey,
  type Envelope,
  type StoredPolicy,
} from './key-guardrail-policy.parts';
import {
  expectStoredPolicy,
  runBuiltinFamily,
  withGateway,
  type CorrectedFamily,
} from './key-guardrail-policy-builtins.parts';

// Companion of GW-E2E-007 (key-guardrail-policy.spec.ts): split from
// key-guardrail-policy-builtins.spec.ts so the two independent fresh-org
// builtin suites run in parallel on separate shards/workers.
test('GW-E2E-007: built-in Language, Topic, Input Validation, and Prompt Injection policies', async ({ page, context, actor, probe }, testInfo) => {
  test.setTimeout(1_200_000);
  const blockedURLs = await blockExternalTraffic(context);
  const suffix = `${testInfo.workerIndex}-b-${Date.now().toString(36)}`;
  const cases = BUILTIN_CASES.slice(3);
  const requestIds: Record<string, string> = {};
  const [, ...keyResps] = await Promise.all([
    actor.api.post<Envelope<{ id: string }>>('/agentcc/provider-credentials/', {
      provider_name: PROVIDER,
      credentials: { api_key: 'synthetic-local-only' },
      api_format: 'openai',
      models_list: ['gpt-4o-mini'],
    }),
    ...cases.map(item => actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-${item.name}-key-${suffix}` })),
  ]);
  const injectionKey = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-r4-injection-key-${suffix}` })).result;
  try {
    await withGateway(async ({ waitForPushed, assertSafeEcho }) => {
      const correctedFamilies: CorrectedFamily[] = [];
      for (const [index, item] of cases.entries()) {
        correctedFamilies.push(await runBuiltinFamily(page, actor, probe, testInfo, item, keyResps[index].result, suffix));
      }

      // 13. injection.New/defaultDetectors and guardrailChecks.js SELECTORS:
      // instruction_override is supported; sensitivity is case-insensitive, not coerced on save.
      const injectionName = `e2e-gw7-r4-injection-${suffix}`;
      const injectionDescription = `e2e-r4-injection-description-${suffix}`;
      const injectionMarker = `e2e-config-r4-injection-${suffix}`;
      await testInfo.attach('r4-injection-seeded-key', { contentType: 'application/json', body: JSON.stringify({ organization: actor.organizationId, key: injectionKey.id, gatewayKey: injectionKey.gateway_key_id, name: injectionName, marker: injectionMarker }) });
      const injectionMetadata = { marker: injectionMarker, keep: [1, 'plain'] };
      const injectionConfig = { categories: ['instruction_override'], sensitivity: 'HIGH', synthetic_note: injectionMetadata };
      const parentR4 = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Name', exact: true }) });
      const injectionEditor = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Prompt Injection configuration (JSON)', exact: true }) });
      const injectionJson = injectionEditor.getByRole('textbox', { name: 'Prompt Injection configuration (JSON)', exact: true });
      const r4Writes: string[] = [];
      const observeR4Write = (req: import('@playwright/test').Request) => {
        if (new URL(req.url()).pathname.startsWith(POLICIES) && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(req.method())) r4Writes.push(req.method());
      };
      page.on('request', observeR4Write);
      try {
        await test.step('check 13: open Prompt Injection and retain malformed JSON', async () => {
          await page.goto(POLICIES_ROUTE);
          await page.getByRole('button', { name: 'New policy', exact: true }).first().click({ timeout: UI_READY });
          await expect(parentR4).toBeVisible({ timeout: UI_READY });
          await parentR4.getByRole('textbox', { name: 'Name', exact: true }).fill(injectionName);
          await parentR4.getByRole('textbox', { name: 'Description', exact: true }).fill(injectionDescription);
          await parentR4.getByRole('combobox', { name: 'API keys', exact: true }).fill(injectionKey.name);
          await page.getByRole('option', { name: new RegExp(`^${injectionKey.name} \\(`) }).click({ timeout: UI_READY });
          await parentR4.getByRole('radio', { name: 'Enforce', exact: true }).check();
          await parentR4.getByRole('checkbox', { name: 'Prompt Injection', exact: true }).check();
          await parentR4.getByRole('button', { name: 'Configure Prompt Injection', exact: true }).click();
          await expect(injectionJson).toHaveValue('{}', { timeout: UI_READY });
          const syntaxDraft = '{\n  "categories": [\n  "sensitivity":\n}';
          await injectionJson.fill(syntaxDraft);
          await injectionEditor.getByRole('button', { name: 'Save', exact: true }).click();
          await expect(injectionJson).toHaveValue(syntaxDraft, { timeout: UI_READY });
          await expect(injectionJson).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
          await expect(injectionEditor.getByText('Enter valid JSON. Original edits are kept for correction.', { exact: true })).toBeVisible({ timeout: UI_READY });
          expect(r4Writes).toEqual([]);
        }, { timeout: UI_READY });
        await test.step('check 13: retain invalid categories and sensitivity without writing', async () => {
          const rawDraft = `\n  ${JSON.stringify({ categories: [42], sensitivity: 42, synthetic_note: injectionMetadata }, null, 2)}  \n`;
          await injectionJson.fill(rawDraft);
          await injectionEditor.getByRole('button', { name: 'Save', exact: true }).click();
          await expect(injectionJson).toHaveValue(rawDraft, { timeout: UI_READY });
          await expect(injectionJson).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
          // GuardrailCheckDialog joins selectedConfigErrors values in field order.
          await expect(injectionEditor.getByText('categories must be an array of supported detector names. Sensitivity must be high, medium or low (case-insensitive).', { exact: true })).toBeVisible({ timeout: UI_READY });
          expect(r4Writes).toEqual([]);
          expect(await probe.pg('SELECT id FROM agentcc_guardrail_policy WHERE organization_id=$1 AND name=$2', [actor.organizationId, injectionName])).toEqual([]);
          await capturePolicyScreenshot(page, testInfo, 'r4-injection-invalid-draft');
        }, { timeout: UI_READY });
        const injectionStored = await test.step('check 13: correct and persist Prompt Injection', async () => {
          await injectionJson.fill(JSON.stringify(injectionConfig, null, 2));
          await injectionEditor.getByRole('button', { name: 'Save', exact: true }).click();
          await expect(injectionEditor).toBeHidden({ timeout: UI_READY });
          const saved = await savePolicy(page);
          expect(saved).toMatchObject({ name: injectionName, scope: 'key', mode: 'enforce', applied_keys: [injectionKey.id], gateway_synced: true });
          expect(r4Writes).toEqual(['POST']);
          await testInfo.attach('r4-injection-policy-id', { contentType: 'application/json', body: JSON.stringify({ policy: saved.id, key: injectionKey.id, gatewayKey: injectionKey.gateway_key_id, name: injectionName, marker: injectionMarker }) });
          // FALLIBILITY-13: change only this expected literal HIGH -> low, never injectionConfig.
          const expectedSensitivity13 = 'HIGH';
          const expected: StoredPolicy = {
            id: saved.id, organization: actor.organizationId, name: injectionName, description: injectionDescription,
            scope: 'key', mode: 'enforce', applied_keys: [injectionKey.id], is_active: true, runs_on_gateway: true,
            checks: [{ name: 'prompt-injection', enabled: true, action: 'block', threshold: 0.8, config: { ...injectionConfig, sensitivity: expectedSensitivity13 } }],
          };
          await expectStoredPolicy(actor, probe, expected, 13);
          return expected;
        }, { timeout: UI_READY });
        await waitForPushed(
          actor.organizationId,
          [...correctedFamilies.map(({ stored, key }) => ({ stored, key })), { stored: injectionStored, key: injectionKey }],
          'checks 10 & 13: exact pushed configuration and assignment',
        );
        await test.step('check 13: reload and reopen the exact Prompt Injection JSON', async () => {
          await page.reload();
          await page.getByRole('button', { name: `Actions for ${injectionName}`, exact: true }).click({ timeout: UI_READY });
          await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
          await expect(parentR4.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(injectionDescription, { timeout: UI_READY });
          await expect(parentR4.getByText(new RegExp(`^${injectionKey.name} \\(`))).toBeVisible({ timeout: UI_READY });
          await parentR4.getByRole('button', { name: 'Configure Prompt Injection', exact: true }).click();
          await expect.poll(async () => JSON.parse(await injectionJson.inputValue()), { timeout: UI_READY }).toEqual(injectionConfig);
          await expect(injectionJson).not.toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
          expect(r4Writes).toEqual(['POST']);
          await capturePolicyScreenshot(page, testInfo, 'r4-injection-saved-reopened');
        }, { timeout: UI_READY });
        await Promise.all([
          ...correctedFamilies.map(({ item, key }) => assertSafeEcho(
            key,
            `plain calm message ${item.name} ${suffix}`,
            `safe-${item.name}`,
            'check 11: exact safe selected-key echo',
            requestIds,
          )),
          assertSafeEcho(
            injectionKey,
            `plain calm message r4 injection ${suffix}`,
            'r4InjectionSafe',
            'check 13: exact safe selected-key echo',
            requestIds,
          ),
        ]);
      } finally {
        page.off('request', observeR4Write);
      }
    });
  } finally {
    await testInfo.attach('request-ids', { body: JSON.stringify({ requests: requestIds }), contentType: 'application/json' });
    await testInfo.attach('blocked-external-urls', { body: JSON.stringify(blockedURLs), contentType: 'application/json' });
  }
});
