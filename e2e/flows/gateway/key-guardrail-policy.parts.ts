import { expect, type Page, type TestInfo } from '@playwright/test';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';

// agentcc/urls.py: AgentccGuardrailPolicyViewSet and AgentccOrgConfigViewSet.
export const POLICIES = '/agentcc/guardrail-policies/';
export const CONFIGS = '/agentcc/org-configs/';
// The stack's generated gateway admin token (bin/e2e), as in GW-E2E-004.
export const ADMIN_TOKEN = E2E.gatewayAdminToken;
// The AWS documentation's example key; the built-in Secret Detection finds it
// (agentcc-gateway/internal/server/guardrail_routes_test.go awsKey).
export const AWS_KEY = 'AKIAIOSFODNN7EXAMPLE';
// agentcc-gateway/internal/middleware/requestid.go; stored as agentcc_request_log.request_id.
export const REQUEST_ID_HEADER = 'x-agentcc-request-id';
// agentcc-gateway/internal/server/handlers.go: set only when a guardrail acted on the request.
export const TRIGGERED_HEADER = 'x-agentcc-guardrail-triggered';
// handlers.go parses the namespace and emits CacheStatus; plugins/cache/plugin.go
// uses miss/hit_exact and skip_key_policy (selected policies never read or store).
export const CACHE_NAMESPACE_HEADER = 'x-agentcc-cache-namespace';
export const CACHE_HEADER = 'x-agentcc-cache';
// The gateway posts each request log to the backend webhook; ingestion is synchronous,
// the poll only absorbs the gateway's flush interval.
export const LOG_VISIBLE = { timeout: POLL.ASYNC_JOB.timeout, intervals: [500, 1000, 2000] };
export const PUSH_POLL = { timeout: POLL.ASYNC_JOB.timeout, intervals: [500, 1000, 2000] };
export const UI_READY = 60_000;
// gateway.e2e.yaml's `openai` entry is the managed mock (see GW-E2E-004).
export const PROVIDER = 'openai';

export type Envelope<T> = { result: T };
export type Policy = { id: string; name: string; scope: string; mode: string; applied_keys: string[]; gateway_synced: boolean };
export type Check = { name: string; enabled: boolean; action: string; config: Record<string, unknown>; threshold: number };
export type StoredPolicy = { id: string; organization: string; name: string; description: string; scope: string; mode: string; applied_keys: string[]; checks: Check[]; is_active: boolean; runs_on_gateway: boolean };
export type KeyPolicyWire = { id: string; name: string; mode: string; key_ids: string[]; checks: Record<string, { enabled: boolean; action: string; confidence_threshold: number; config?: Record<string, unknown> }> };
export type GatewayConfigs = { data: Record<string, { cache?: { enabled: boolean }; guardrails?: { key_policies?: KeyPolicyWire[] } }> };
// agentcc/models/request_log.py and services/log_ingestion.py: api_key_id is the
// gateway key ID, not the API key model's primary key; cache_hit is a PG boolean.
export type RequestLog = { request_id: string; api_key_id: string; status_code: number; cache_hit: boolean; guardrail_results: GuardrailEntry[] | null };
export type GuardrailEntry = { name: string; action: string; policy_name?: string; policy_scope?: string; mode?: string; outcome?: string; would_action?: string };
export type CreatedKey = { id: string; key: string; gateway_key_id: string; name: string };
export type BuiltinCase = {
  name: string;
  label: string;
  invalid: Record<string, unknown>;
  valid: Record<string, unknown>;
  error: string;
  help: string;
  /** The configuration that a new check starts with, {} when it is left out. */
  starts?: Record<string, unknown>;
};

// guardrailChecks.js SELECTORS/selectedConfigErrors/BUILTIN_CONFIG_HELP and
// AgentccGuardrailPolicySerializer: independent invalid/valid authored examples.
export const BUILTIN_CASES: BuiltinCase[] = [
  { name: 'pii-detection', label: 'PII Detection', invalid: { entities: [42] }, valid: { entities: ['email'] }, error: 'entities must be an array of supported detector names.', help: 'Omitted or empty selectors use the default detectors.', starts: { international_formats: true } },
  { name: 'content-moderation', label: 'Content Moderation', invalid: { categories: [42] }, valid: { categories: ['toxicity'] }, error: 'categories must be an array of supported detector names.', help: 'Omitted or empty selectors use the default detectors.' },
  { name: 'secret-detection', label: 'Secret Detection', invalid: { types: [42] }, valid: { types: ['github_token'] }, error: 'types must be an array of supported detector names.', help: 'Omitted or empty selectors use the default detectors.' },
  { name: 'language-detection', label: 'Language Detection', invalid: { allowed_scripts: 'latin' }, valid: { allowed_scripts: ['latin'] }, error: 'allowed_scripts must be an array of strings.', help: 'Empty settings impose no restriction.' },
  { name: 'topic-restriction', label: 'Topic Restriction', invalid: { forbidden_topics: [{ name: 'synthetic', keywords: 'forbidden-marker' }] }, valid: { forbidden_topics: [{ name: 'synthetic', keywords: ['forbidden-marker'] }] }, error: 'forbidden_topics keywords must be a nonempty array of strings.', help: 'Empty settings impose no restriction.' },
  { name: 'input-validation', label: 'Input Validation', invalid: { deny_patterns: ['['] }, valid: { min_message_length: 0, max_message_length: 200, max_total_length: 400, deny_patterns: ['forbidden-marker'], require_patterns: ['plain'] }, error: 'deny_patterns: Pattern has an unterminated character class.', help: 'zero disables a limit.' },
];

export async function openPoliciesPage(page: Page, { refresh = false } = {}): Promise<void> {
  const policiesTab = page.getByRole('tab', { name: 'Policies', exact: true });
  if (await policiesTab.isVisible()) {
    if (refresh) {
      // A policy written outside this page (the API) shows after a reload, as
      // for a user; switching tabs keeps the cached list.
      await page.reload();
    }
    await policiesTab.click({ timeout: UI_READY });
  } else {
    await page.getByTestId('omega-product-switcher').click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: /AI Gateway/i }).click({ timeout: UI_READY });
    await page.getByRole('link', { name: 'Guardrails', exact: true }).click({ timeout: UI_READY });
    await policiesTab.click({ timeout: UI_READY });
  }
  await expect(page).toHaveURL(/\/dashboard\/gateway\/guardrails\/policies\/?$/, { timeout: UI_READY });
  await expect(page.getByRole('button', { name: 'New policy', exact: true }).first()).toBeVisible({ timeout: UI_READY });
}

export async function savePolicy(current: Page): Promise<Policy> {
  const saved = current.waitForResponse(
    res => res.url().includes(POLICIES) && ['POST', 'PATCH'].includes(res.request().method()),
    { timeout: UI_READY },
  );
  await current.getByRole('button', { name: 'Save policy', exact: true }).click();
  const res = await saved;
  expect(res.status()).toBe(200);
  return (await res.json() as Envelope<Policy>).result;
}

export async function capturePolicyScreenshot(page: Page, testInfo: TestInfo, name: string): Promise<void> {
  const path = testInfo.outputPath(`${name}.png`);
  await page.screenshot({ path, fullPage: true, animations: 'disabled', mask: [page.locator('.MuiAutocomplete-root')] });
  await testInfo.attach(name, { path, contentType: 'image/png' });
}
