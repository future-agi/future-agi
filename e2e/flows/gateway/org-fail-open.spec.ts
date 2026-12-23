import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { authInitScript } from '../../lib/auth';
import { LICENSED_EMAIL_PREFIX } from '../../lib/licensed-customer';
import { provisionActor } from '../../lib/provisioning';

// GuardrailManagementSection.jsx TAB_SLUGS and its Configuration tab's Save and activate.
const RULES_ROUTE = '/dashboard/gateway/guardrails/configuration';
// agentcc/urls.py and AgentccOrgConfigViewSet.active/create.
const CONFIGS = '/agentcc/org-configs/';
// The stack's generated gateway admin token (bin/e2e), as in GW-E2E-002.
const ADMIN_TOKEN = E2E.gatewayAdminToken;
// A Future AGI check with a template and keys of its own whose evaluation call
// times out: its own timeout (agentcc-gateway guardrails/futureagi/futureagi.go
// build) ends the call before it connects, so nothing leaves the stack and no
// outbound address is saved. The gateway refuses it as a check that failed to
// run: 503, type guardrail, code guardrail_unavailable (guardrails/execution.go
// failureReply), and fail-open admits it. A check that cannot run because of
// its own configuration (guardrail_misconfigured, such as one without keys) is
// refused even under fail-open (guardrails/plugin.go runGuardrailSafe), so it
// is no outage. Saving one without a template is refused. Its name is not
// futureagi-eval, so the platform's own keys and address are never added to it
// (config_push._inject_fi_credentials).
const UNAVAILABLE_CHECK_CONFIG = {
  provider: 'futureagi',
  eval_ids: ['76'],
  api_key: 'synthetic-local-only',
  secret_key: 'synthetic-local-only',
  timeout: '1ns',
};
// The local mock's plain-http address, which a guardrail check may not name
// (agentcc/services/outbound_settings.py url_error).
const HTTP_GUARDRAIL_URL = 'http://mock-llm:8080/unavailable-guardrail';
const UI_READY = 60_000;

type Config = { id: string; guardrails: { fail_open: boolean } };
type Envelope = { result: Config };
type GatewayConfigs = { data: Record<string, { guardrails: { fail_open: boolean } }> };

test('GW-E2E-004: an organization explicitly opts into continuing after a guardrail outage', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-004',
    area: 'gateway',
    userGoal: 'An organization owner explicitly opts into continuing through a failed guardrail, and can turn that permission off again',
    steps: [
      'seed a local mock provider and a guardrail check whose evaluation call times out, without opting into fail-open',
      'open Guardrails Rules and see Fail Open off; a gateway request is refused',
      'turn Fail Open on, save and reload; the same request succeeds with its unique mock echo',
      'turn Fail Open off, save and reload; the same request is refused again',
      'submit an invalid boolean and confirm no configuration version is created',
      'submit the check with a plain-http address and see it refused with its field path',
    ],
    backendChecks: [
      'the active organization config and pushed gateway config store false before opt-in, true after opt-in, and false after revocation',
      'the gateway refuses the timed-out check as unavailable before opt-in and after revocation, and returns the unique mock echo only while opted in',
      'an invalid boolean is refused without creating a configuration version',
      'a check URL that is not https is refused with its field path, without repeating the address or creating a configuration version',
    ],
  }),
}, async ({ browser, probe }, testInfo) => {
  // Seven UI waits, three pushes, three HTTP requests and seeding headroom.
  test.setTimeout(720_000);
  // The blocking check, provider, key and request logs below belong to an
  // organization of this test's own, so later specs on the worker's shared
  // actor never see them. It is a licensed customer, since a Future AGI check
  // needs the Protect licence.
  const accounts = await request.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(accounts, `licensed-gw-optin-${testInfo.workerIndex}`);
  expect(actor.email.startsWith(LICENSED_EMAIL_PREFIX)).toBe(true);
  const context = await browser.newContext({ baseURL: E2E.appUrl });
  await context.addInitScript(authInitScript, {
    access: actor.tokens.access,
    refresh: actor.tokens.refresh,
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  const page = await context.newPage();
  const blockedURLs: string[] = [];
  await context.route('**/*', route => {
    const host = new URL(route.request().url()).hostname;
    if (['localhost', '127.0.0.1', 'backend', 'frontend', 'mock-llm', 'agentcc-gateway'].includes(host)) return route.continue();
    blockedURLs.push(route.request().url());
    return route.abort();
  });
  const name = `e2e-optin-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // gateway.e2e.yaml's `openai` entry is the managed mock. An org provider with that
  // ID and no base_url inherits its upstream (OrgProviderCache.baseConfig), so the
  // flow reaches the mock without setting a provider URL of its own.
  const provider = 'openai';
  const check = `${name}-check`;
  // Bodies pinned from the provider credential, key and org-config serializers.
  const credential = await actor.api.post<{ result: { id: string } }>('/agentcc/provider-credentials/', {
    provider_name: provider,
    credentials: { api_key: 'synthetic-local-only' },
    api_format: 'openai',
    models_list: ['gpt-4o-mini'],
  });
  const key = await actor.api.post<{ result: { id: string; key: string } }>('/agentcc/api-keys/', { name });
  const seed = await actor.api.post<Envelope>(CONFIGS, {
    guardrails: {
      pipeline_mode: 'parallel',
      timeout_ms: 1000,
      checks: { [check]: { enabled: true, action: 'block', confidence_threshold: 1, config: UNAVAILABLE_CHECK_CONFIG } },
    },
    change_description: name,
  });
  await testInfo.attach('seeded-ids', {
    body: JSON.stringify({ organization: actor.organizationId, provider: credential.result.id, key: key.result.id, config: seed.result.id, name, check }),
    contentType: 'application/json',
  });
  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  try {
    const assertPolicy = async (expected: boolean) => {
      const active = await actor.api.get<Envelope>(`${CONFIGS}active/`);
      expect(active.result.guardrails.fail_open).toBe(expected);
      await expect.poll(async () => {
        const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
        expect(res.status()).toBe(200);
        const wire = await res.json() as GatewayConfigs;
        const pushed = wire.data[actor.organizationId]?.guardrails;
        expect(pushed).toBeDefined();
        return pushed.fail_open;
      // tenant.GuardrailConfig.FailOpen is *bool with json:"fail_open,omitempty":
      // Django pushes an explicit boolean (false by default), so FailOpen is non-nil.
      }, POLL.ASYNC_JOB).toBe(expected);
    };
    const send = () => gateway.post('/v1/chat/completions', {
      headers: { Authorization: `Bearer ${key.result.key}` },
      data: { model: `${provider}/gpt-4o-mini`, messages: [{ role: 'user', content: name }] },
    });
    const save = async () => {
      const saved = page.waitForResponse(res => res.url().endsWith(CONFIGS) && res.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Save and activate', exact: true }).click();
      expect((await saved).status()).toBe(200);
      await page.reload();
    };

    await page.goto(RULES_ROUTE);
    const toggle = page.getByRole('checkbox', { name: 'Fail Open' });
    await expect(toggle).not.toBeChecked({ timeout: UI_READY });
    await assertPolicy(false);
    const closed = await send();
    expect(closed.status(), await closed.text()).toBe(503);
    expect(await closed.json()).toMatchObject({ error: { type: 'guardrail', code: 'guardrail_unavailable' } });
    expect(await closed.json()).not.toHaveProperty('choices');

    await toggle.check();
    await save();
    await expect(toggle).toBeChecked({ timeout: UI_READY });
    await assertPolicy(true);
    const open = await send();
    expect(open.status(), await open.text()).toBe(200);
    expect((await open.json()).choices[0].message.content).toBe(`echo: ${name}`);

    await toggle.uncheck();
    await save();
    await expect(toggle).not.toBeChecked({ timeout: UI_READY });
    await assertPolicy(false);
    const revoked = await send();
    expect(revoked.status(), await revoked.text()).toBe(503);
    expect(await revoked.json()).toMatchObject({ error: { type: 'guardrail', code: 'guardrail_unavailable' } });
    expect(await revoked.json()).not.toHaveProperty('choices');

    // Pin the immutable version table from AgentccOrgConfig.Meta.db_table.
    const versions = async () => (await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM agentcc_org_config WHERE organization_id = $1',
      [actor.organizationId],
    ))[0].n;
    const before = await versions();
    await expect(actor.api.post(CONFIGS, { guardrails: { fail_open: 'not-a-boolean' } })).rejects.toMatchObject({ status: 400 });
    expect(await versions()).toBe(before);

    // AgentccOrgConfigWriteSerializer.validate_guardrails refuses the http
    // address; the error envelope's details name the field path only.
    const http = await actor.api.request<{ details: Record<string, string[]> }>('post', CONFIGS, {
      data: { guardrails: { checks: { [check]: { enabled: true, action: 'block', config: { url: HTTP_GUARDRAIL_URL } } } } },
    });
    expect(http.status, JSON.stringify(http.body)).toBe(400);
    expect(http.body.details).toEqual({ guardrails: [`guardrails.checks.${check}.config.url must be an https URL`] });
    expect(JSON.stringify(http.body)).not.toContain('mock-llm');
    expect(await versions()).toBe(before);
  } finally {
    await testInfo.attach('blocked-external-urls', { body: JSON.stringify(blockedURLs), contentType: 'application/json' });
    await gateway.dispose();
    await context.close();
    await accounts.dispose();
  }
});
