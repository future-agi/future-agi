import { request, type Page, type TestInfo } from '@playwright/test';
import { test, expect } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';
import {
  ADMIN_TOKEN,
  CACHE_HEADER,
  POLICIES,
  PROVIDER,
  PUSH_POLL,
  REQUEST_ID_HEADER,
  TRIGGERED_HEADER,
  UI_READY,
  capturePolicyScreenshot,
  openPoliciesPage,
  savePolicy,
  type BuiltinCase,
  type Check,
  type CreatedKey,
  type Envelope,
  type GatewayConfigs,
  type Policy,
  type StoredPolicy,
} from './key-guardrail-policy.parts';

export type CorrectedFamily = { item: BuiltinCase; key: CreatedKey; stored: StoredPolicy };

export async function withGateway<T>(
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
      let res!: Awaited<ReturnType<typeof gateway.post>>;
      // Newly created family keys propagate on the gateway's key-sync tick, which
      // can lag behind policy push (returning 401 briefly). Poll only while 401 so
      // real policy or server errors fail immediately.
      await expect.poll(async () => {
        res = await gateway.post('/v1/chat/completions', {
          headers: { Authorization: `Bearer ${key.key}` },
          data: { model: `${PROVIDER}/gpt-4o-mini`, messages: [{ role: 'user', content }] },
        });
        return res.status();
      }, {
        ...PUSH_POLL,
        message: `${label}: wait for gateway key sync to accept newly created family key`,
      }).not.toBe(401);
      expect(res.status(), await res.text()).toBe(200);
      const body = await res.json() as { choices: Array<{ message: { content: string } }> };
      expect(body.choices[0].message.content, assertionMessage).toBe(`echo: ${content}`);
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

export async function expectStoredPolicy(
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

export async function runBuiltinFamily(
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
      await openPoliciesPage(page);
      await page.getByRole('button', { name: 'New policy', exact: true }).first().click({ timeout: UI_READY });
      await expect(parent).toBeVisible({ timeout: UI_READY });
      await parent.getByRole('textbox', { name: 'Name', exact: true }).fill(name);
      await parent.getByRole('textbox', { name: 'Description', exact: true }).fill(description);
      await parent.getByRole('combobox', { name: 'API keys', exact: true }).fill(key.name);
      await page.getByRole('option', { name: new RegExp(`^${key.name} \\(`) }).click({ timeout: UI_READY });
      await parent.getByRole('radio', { name: 'Enforce', exact: true }).check();
      await parent.getByRole('checkbox', { name: item.label, exact: true }).check();
      await parent.getByRole('button', { name: `Configure ${item.label}`, exact: true }).click();
      await expect(async () => {
        expect(JSON.parse(await json.inputValue())).toEqual(item.starts ?? {});
      }).toPass({ timeout: UI_READY });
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
      // Close both dialogs, unchanged, as a user would: the next family reaches
      // the policies page by clicks, and an open modal would cover them.
      await editor.getByRole('button', { name: 'Close', exact: true }).click();
      await expect(editor).toBeHidden({ timeout: UI_READY });
      await parent.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(parent).toBeHidden({ timeout: UI_READY });
      expect(familyWrites).toEqual(['POST']);
    }, { timeout: UI_READY });

    return { item, key, stored };
  } finally {
    page.off('request', observeFamilyWrite);
  }
}
