import { request, type Page, type TestInfo } from '@playwright/test';
import { test, expect } from '../../lib/fresh-actor';
import { E2E } from '../../lib/env';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';
import {
  ADMIN_TOKEN,
  BUILTIN_CASES,
  CACHE_HEADER,
  POLICIES,
  POLICIES_ROUTE,
  PROVIDER,
  PUSH_POLL,
  REQUEST_ID_HEADER,
  TRIGGERED_HEADER,
  UI_READY,
  blockExternalTraffic,
  capturePolicyScreenshot,
  savePolicy,
  type BuiltinCase,
  type Check,
  type CreatedKey,
  type Envelope,
  type GatewayConfigs,
  type Policy,
  type StoredPolicy,
} from './key-guardrail-policy.parts';

type CorrectedFamily = { item: BuiltinCase; key: CreatedKey; stored: StoredPolicy };

async function withGateway<T>(
  fn: (ops: {
    waitForPushed: (
      orgId: string,
      entries: Array<{ stored: StoredPolicy; key: CreatedKey }>,
      message: string,
    ) => Promise<void>;
    assertSafeEcho: (
      key: CreatedKey,
      content: string,
      label: string,
      assertionMessage: string,
      requestIds: Record<string, string>,
    ) => Promise<void>;
  }) => Promise<T>,
): Promise<T> {
  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  try {
    const waitForPushed = async (
      orgId: string,
      entries: Array<{ stored: StoredPolicy; key: CreatedKey }>,
      message: string,
    ) => {
      const expected = entries.map(({ stored, key }) => ({
        id: stored.id,
        name: stored.name,
        mode: 'enforce',
        key_ids: [key.gateway_key_id],
        checks: Object.fromEntries(
          stored.checks.map(item => [
            item.name,
            { enabled: item.enabled, action: item.action, confidence_threshold: item.threshold, config: item.config },
          ]),
        ),
      })).sort((a, b) => a.id.localeCompare(b.id));
      const ids = new Set(entries.map(entry => entry.stored.id));
      await expect.poll(async () => {
        const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
        expect(res.status()).toBe(200);
        const wire = await res.json() as GatewayConfigs;
        return wire.data[orgId]?.guardrails?.key_policies
          ?.filter(policy => ids.has(policy.id))
          .map(({ id, name, mode, key_ids, checks }) => ({ id, name, mode, key_ids, checks }))
          .sort((a, b) => a.id.localeCompare(b.id));
      }, { ...PUSH_POLL, message }).toEqual(expected);
    };
    const assertSafeEcho = async (
      key: CreatedKey,
      content: string,
      label: string,
      assertionMessage: string,
      requestIds: Record<string, string>,
    ) => {
      const res = await gateway.post('/v1/chat/completions', {
        headers: { Authorization: `Bearer ${key.key}` },
        data: { model: `${PROVIDER}/gpt-4o-mini`, messages: [{ role: 'user', content }] },
      });
      expect(res.status(), await res.text()).toBe(200);
      expect((await res.json()).choices[0].message.content, assertionMessage).toBe(`echo: ${content}`);
      expect(res.headers()[TRIGGERED_HEADER]).toBeUndefined();
      expect(res.headers()[CACHE_HEADER]).toBe('skip_key_policy');
      const id = res.headers()[REQUEST_ID_HEADER];
      expect(id).toBeTruthy();
      expect(Object.values(requestIds)).not.toContain(id);
      requestIds[label] = id;
    };
    return await fn({ waitForPushed, assertSafeEcho });
  } finally {
    await gateway.dispose();
  }
}

async function expectStoredPolicy(
  actor: TestActor,
  probe: StateProbe,
  expected: StoredPolicy,
  check: number,
): Promise<void> {
  const [detailResp, rows] = await Promise.all([
    actor.api.get<Envelope<StoredPolicy>>(`${POLICIES}${expected.id}/`),
    probe.pg<StoredPolicy>(
      'SELECT id, organization_id AS organization, name, description, scope, mode, applied_keys, checks, is_active, runs_on_gateway FROM agentcc_guardrail_policy WHERE id=$1 AND organization_id=$2 AND deleted=false',
      [expected.id, actor.organizationId],
    ),
  ]);
  const detail = detailResp.result;
  const actual = {
    id: detail.id,
    organization: detail.organization,
    name: detail.name,
    description: detail.description,
    scope: detail.scope,
    mode: detail.mode,
    applied_keys: detail.applied_keys,
    checks: detail.checks,
    is_active: detail.is_active,
    runs_on_gateway: detail.runs_on_gateway,
  };
  expect(actual, `check ${check}: exact persisted API configuration`).toEqual(expected);
  expect(rows, `check ${check}: exact persisted PostgreSQL configuration`).toEqual([expected]);
}

async function runBuiltinFamily(
  page: Page,
  actor: TestActor,
  probe: StateProbe,
  testInfo: TestInfo,
  item: BuiltinCase,
  key: CreatedKey,
  suffix: string,
): Promise<CorrectedFamily> {
  const name = `e2e-gw7-${item.name}-${suffix}`;
  const description = `e2e-description-${item.name}-${suffix}`;
  const marker = `e2e-config-${item.name}-${suffix}`;
  const valid = { ...item.valid, synthetic_note: { marker, keep: [1, 'plain'] } };
  const invalid = { ...item.invalid, synthetic_note: { marker, keep: [1, 'plain'] } };
  const checks: Check[] = [{ name: item.name, enabled: true, action: 'block', config: valid, threshold: 0.8 }];
  const parent = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Name', exact: true }) });
  const editor = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: `${item.label} configuration (JSON)`, exact: true }) });
  const json = editor.getByRole('textbox', { name: `${item.label} configuration (JSON)`, exact: true });
  const familyWrites: string[] = [];
  const observeFamilyWrite = (req: import('@playwright/test').Request) => {
    if (new URL(req.url()).pathname.startsWith(POLICIES) && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(req.method())) familyWrites.push(req.method());
  };
  page.on('request', observeFamilyWrite);
  try {
    await test.step(`${item.label}: retain syntax and schema drafts without writing`, async () => {
      await page.goto(POLICIES_ROUTE);
      await page.getByRole('button', { name: 'New policy', exact: true }).first().click({ timeout: UI_READY });
      await expect(parent).toBeVisible({ timeout: UI_READY });
      await parent.getByRole('textbox', { name: 'Name', exact: true }).fill(name);
      await parent.getByRole('textbox', { name: 'Description', exact: true }).fill(description);
      await parent.getByRole('combobox', { name: 'API keys', exact: true }).fill(key.name);
      await page.getByRole('option', { name: new RegExp(`^${key.name} \\(`) }).click({ timeout: UI_READY });
      await parent.getByRole('radio', { name: 'Enforce', exact: true }).check();
      await parent.getByRole('checkbox', { name: item.label, exact: true }).check();
      await parent.getByRole('button', { name: `Configure ${item.label}`, exact: true }).click();
      await expect(json).toHaveValue('{}', { timeout: UI_READY });
      await expect(editor.getByText(item.help, { exact: false })).toBeVisible({ timeout: UI_READY });
      const syntaxDraft = '{\n  "synthetic_note": \n}';
      await json.fill(syntaxDraft);
      await editor.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(json).toHaveValue(syntaxDraft, { timeout: UI_READY });
      await expect(json).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
      await expect(editor.getByText('Enter valid JSON. Original edits are kept for correction.', { exact: true })).toBeVisible({ timeout: UI_READY });
      expect(familyWrites).toEqual([]);
      const rawDraft = `\n  ${JSON.stringify(invalid, null, 2)}  \n`;
      await json.fill(rawDraft);
      await editor.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(json).toHaveValue(rawDraft, { timeout: UI_READY });
      await expect(json).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
      await expect(editor.getByText(item.error, { exact: true })).toBeVisible({ timeout: UI_READY });
      expect(familyWrites).toEqual([]);
      await capturePolicyScreenshot(page, testInfo, `${item.name}-invalid-draft`);
    }, { timeout: UI_READY });

    await test.step(`${item.label}: disabled draft cannot be re-enabled uncorrected`, async () => {
      await editor.getByRole('checkbox', { name: 'Enabled', exact: true }).uncheck();
      await editor.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(editor).toBeHidden({ timeout: UI_READY });
      await expect(parent.getByRole('checkbox', { name: item.label, exact: true })).not.toBeChecked({ timeout: UI_READY });
      expect(familyWrites).toEqual([]);
      await parent.getByRole('checkbox', { name: item.label, exact: true }).check();
      await parent.getByRole('button', { name: 'Save policy', exact: true }).click();
      await expect(parent.getByText(`${item.label}: ${item.error} Open Configure to correct it, or disable the check.`, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(parent.getByRole('textbox', { name: 'Name', exact: true })).toHaveValue(name, { timeout: UI_READY });
      await expect(parent.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(description, { timeout: UI_READY });
      // The selected chip uses the same existing key-name label as the picker.
      await expect(parent.getByText(new RegExp(`^${key.name} \\(`))).toBeVisible({ timeout: UI_READY });
      expect(familyWrites).toEqual([]);
      expect(await probe.pg('SELECT id FROM agentcc_guardrail_policy WHERE organization_id=$1 AND name=$2', [actor.organizationId, name])).toEqual([]);
      await capturePolicyScreenshot(page, testInfo, `${item.name}-parent-refusal`);
    }, { timeout: UI_READY });

    let saved: Policy;
    let stored!: StoredPolicy;
    await test.step(`${item.label}: correct and persist the exact intended configuration`, async () => {
      await parent.getByRole('button', { name: `Configure ${item.label}`, exact: true }).click();
      await expect(json).toBeVisible({ timeout: UI_READY });
      expect(JSON.parse(await json.inputValue())).toEqual(invalid);
      await json.fill(JSON.stringify(valid, null, 2));
      await editor.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(editor).toBeHidden({ timeout: UI_READY });
      saved = await savePolicy(page);
      expect(saved).toMatchObject({ name, scope: 'key', mode: 'enforce', applied_keys: [key.id], gateway_synced: true });
      expect(familyWrites).toEqual(['POST']);
      await testInfo.attach(`${item.name}-seeded-ids`, { contentType: 'application/json', body: JSON.stringify({ organization: actor.organizationId, policy: saved.id, key: key.id, gatewayKey: key.gateway_key_id, name, marker }) });
      const expected: StoredPolicy = { id: saved.id, organization: actor.organizationId, name, description, scope: 'key', mode: 'enforce', applied_keys: [key.id], checks, is_active: true, runs_on_gateway: true };
      // Separate expectation anchor: fallibility changes only this expected
      // marker, never the JSON authored in the browser.
      const expectedPersisted = { ...expected, checks: [{ ...checks[0], config: { ...valid, synthetic_note: { marker, keep: [1, 'plain'] } } }] };
      await expectStoredPolicy(actor, probe, expectedPersisted, 9);
      stored = expected;
    }, { timeout: UI_READY });

    await test.step(`${item.label}: reload and reopen the saved JSON`, async () => {
      await page.reload();
      await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
      await expect(parent.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(description, { timeout: UI_READY });
      await expect(parent.getByText(new RegExp(`^${key.name} \\(`))).toBeVisible({ timeout: UI_READY });
      await parent.getByRole('button', { name: `Configure ${item.label}`, exact: true }).click();
      // PostgreSQL jsonb may reorder object keys; compare the complete authored
      // value, not its insertion-order serialization. Arrays and values stay exact.
      await expect.poll(async () => JSON.parse(await json.inputValue()), { timeout: UI_READY }).toEqual(valid);
      await expect(json).not.toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
      await capturePolicyScreenshot(page, testInfo, `${item.name}-saved-reopened`);
      expect(familyWrites).toEqual(['POST']);
    }, { timeout: UI_READY });

    return { item, key, stored };
  } finally {
    page.off('request', observeFamilyWrite);
  }
}

// Companion of GW-E2E-007 (key-guardrail-policy.spec.ts): two independent
// fresh-org tests cover the six built-in JSON families (checks 9–11), Prompt
// Injection (check 13), and Content Moderation threshold correction (check 14)
// in parallel with zero org-config push contention.
test('GW-E2E-007: built-in PII, Content Moderation with threshold correction, and Secret Detection policies', async ({ page, context, actor, probe }, testInfo) => {
  test.setTimeout(1_200_000);
  const blockedURLs = await blockExternalTraffic(context);
  const suffix = `${testInfo.workerIndex}-a-${Date.now().toString(36)}`;
  const cases = BUILTIN_CASES.slice(0, 3);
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
  try {
    await withGateway(async ({ waitForPushed, assertSafeEcho }) => {
      const correctedFamilies: CorrectedFamily[] = [];
      for (const [index, item] of cases.entries()) {
        correctedFamilies.push(await runBuiltinFamily(page, actor, probe, testInfo, item, keyResps[index].result, suffix));
      }
      await waitForPushed(
        actor.organizationId,
        correctedFamilies.map(({ stored, key }) => ({ stored, key })),
        'check 10: exact pushed configuration and assignment',
      );
      await Promise.all(correctedFamilies.map(({ item, key }) => assertSafeEcho(
        key,
        `plain calm message ${item.name} ${suffix}`,
        `safe-${item.name}`,
        'check 11: exact safe selected-key echo',
        requestIds,
      )));

      // 14. Reuse the original Content Moderation policy and its unknown metadata.
      // guardrailChecks.js moderationErrors: toxicity has 15 phrases; 15/50 < outer .8.
      const moderation = correctedFamilies.find(family => family.item.name === 'content-moderation')!;
      const moderationConfig = { ...moderation.stored.checks[0].config, categories: ['toxicity'], category_threshold: 3 };
      const parentR4 = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Name', exact: true }) });
      const moderationEditor = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Content Moderation configuration (JSON)', exact: true }) });
      const moderationJson = moderationEditor.getByRole('textbox', { name: 'Content Moderation configuration (JSON)', exact: true });
      const r4Writes: string[] = [];
      const observeR4Write = (req: import('@playwright/test').Request) => {
        if (new URL(req.url()).pathname.startsWith(POLICIES) && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(req.method())) r4Writes.push(req.method());
      };
      page.on('request', observeR4Write);
      try {
        await test.step('check 14: reopen the existing Content Moderation configuration', async () => {
          await page.goto(POLICIES_ROUTE);
          await page.getByRole('button', { name: `Actions for ${moderation.stored.name}`, exact: true }).click({ timeout: UI_READY });
          await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
          await expect(parentR4.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(moderation.stored.description, { timeout: UI_READY });
          await expect(parentR4.getByText(new RegExp(`^${moderation.key.name} \\(`))).toBeVisible({ timeout: UI_READY });
          await parentR4.getByRole('button', { name: 'Configure Content Moderation', exact: true }).click();
          await expect.poll(async () => JSON.parse(await moderationJson.inputValue()), { timeout: UI_READY }).toEqual(moderation.stored.checks[0].config);
          await expect(moderationEditor.getByText('Confidence Threshold: 0.80', { exact: true })).toBeVisible({ timeout: UI_READY });
        }, { timeout: UI_READY });
        await test.step('check 14: retain an unreachable count without writing', async () => {
          const rawDraft = `\n  ${JSON.stringify({ ...moderationConfig, category_threshold: 50 }, null, 2)}  \n`;
          await moderationJson.fill(rawDraft);
          await moderationEditor.getByRole('button', { name: 'Save', exact: true }).click();
          await expect(moderationJson).toHaveValue(rawDraft, { timeout: UI_READY });
          await expect(moderationJson).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
          await expect(moderationEditor.getByText('category_threshold and weights cannot exceed the confidence threshold.', { exact: true })).toBeVisible({ timeout: UI_READY });
          expect(r4Writes).toEqual([]);
          await expectStoredPolicy(actor, probe, moderation.stored, 14);
          await capturePolicyScreenshot(page, testInfo, 'r4-moderation-unreachable-draft');
        }, { timeout: UI_READY });
        const moderationStored = await test.step('check 14: correct count to 3 and preserve the original policy', async () => {
          await moderationJson.fill(JSON.stringify(moderationConfig, null, 2));
          await moderationEditor.getByRole('button', { name: 'Save', exact: true }).click();
          await expect(moderationEditor).toBeHidden({ timeout: UI_READY });
          const saved = await savePolicy(page);
          expect(saved).toMatchObject({ id: moderation.stored.id, name: moderation.stored.name, scope: 'key', mode: 'enforce', applied_keys: [moderation.key.id], gateway_synced: true });
          expect(r4Writes).toEqual(['PATCH']);
          await testInfo.attach('r4-moderation-preserved-ids', { contentType: 'application/json', body: JSON.stringify({ policy: saved.id, key: moderation.key.id, gatewayKey: moderation.key.gateway_key_id, metadata: moderation.stored.checks[0].config.synthetic_note }) });
          // FALLIBILITY-14: change only this expected literal 3 -> 4, never moderationConfig.
          const expectedCount14 = 3;
          const expected: StoredPolicy = { ...moderation.stored, checks: [{ ...moderation.stored.checks[0], config: { ...moderationConfig, category_threshold: expectedCount14 } }] };
          await expectStoredPolicy(actor, probe, expected, 14);
          return expected;
        }, { timeout: UI_READY });
        await waitForPushed(actor.organizationId, [{ stored: moderationStored, key: moderation.key }], 'check 14: exact pushed configuration and assignment');
        await test.step('check 14: reload and reopen count 3 with the previous metadata', async () => {
          await page.reload();
          await page.getByRole('button', { name: `Actions for ${moderation.stored.name}`, exact: true }).click({ timeout: UI_READY });
          await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
          await expect(parentR4.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(moderation.stored.description, { timeout: UI_READY });
          await expect(parentR4.getByText(new RegExp(`^${moderation.key.name} \\(`))).toBeVisible({ timeout: UI_READY });
          await parentR4.getByRole('button', { name: 'Configure Content Moderation', exact: true }).click();
          await expect.poll(async () => JSON.parse(await moderationJson.inputValue()), { timeout: UI_READY }).toEqual(moderationConfig);
          await expect(moderationJson).not.toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
          await expect(moderationEditor.getByText('Confidence Threshold: 0.80', { exact: true })).toBeVisible({ timeout: UI_READY });
          expect(r4Writes).toEqual(['PATCH']);
          await capturePolicyScreenshot(page, testInfo, 'r4-moderation-saved-reopened');
        }, { timeout: UI_READY });
      } finally {
        page.off('request', observeR4Write);
      }
    });
  } finally {
    await testInfo.attach('request-ids', { body: JSON.stringify({ requests: requestIds }), contentType: 'application/json' });
    await testInfo.attach('blocked-external-urls', { body: JSON.stringify(blockedURLs), contentType: 'application/json' });
  }
});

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
