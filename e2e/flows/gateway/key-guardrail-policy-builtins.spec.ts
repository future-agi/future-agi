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

// Companion of GW-E2E-007 (key-guardrail-policy.spec.ts); split across
// key-guardrail-policy-builtins.spec.ts and
// key-guardrail-policy-builtins-extended.spec.ts so the two fresh-org tests
// schedule onto separate shards/workers cleanly.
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
