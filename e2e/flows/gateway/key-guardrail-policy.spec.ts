import { request, type APIResponse, type Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
// paths.dashboard.gateway.root and .guardrails.root; GuardrailManagementSection.jsx TAB_SLUGS
// ("policies"). Asserted after the sidebar path and on reload, never opened directly.
const GATEWAY_ROUTE = '/dashboard/gateway';
const GUARDRAILS_ROUTE = '/dashboard/gateway/guardrails';
const POLICIES_ROUTE = '/dashboard/gateway/guardrails/policies';
// accounts/views/workspace_management.py ManageTeamView.post, the organization setup step
// (lib/page-sign-in.ts runs it for its worker actor): names the organization and clears
// Organization.is_new, so signing in lands in the app instead of /auth/jwt/setup-org.
const ORG_SETUP = '/accounts/team/users/';
// agentcc/urls.py: AgentccGuardrailPolicyViewSet and AgentccOrgConfigViewSet.
const POLICIES = '/agentcc/guardrail-policies/';
const CONFIGS = '/agentcc/org-configs/';
// docker-compose.distributed.yml default admin token, as in GW-E2E-004.
const ADMIN_TOKEN = 'local-dev-only-admin-token-replace-me';
// The AWS documentation's example key; the built-in Secret Detection finds it
// (agentcc-gateway/internal/server/guardrail_routes_test.go awsKey).
const AWS_KEY = 'AKIAIOSFODNN7EXAMPLE';
// agentcc-gateway/internal/middleware/requestid.go; stored as agentcc_request_log.request_id.
const REQUEST_ID_HEADER = 'x-agentcc-request-id';
// agentcc-gateway/internal/server/handlers.go: set only when a guardrail acted on the request.
const TRIGGERED_HEADER = 'x-agentcc-guardrail-triggered';
// handlers.go parses the namespace and emits CacheStatus; plugins/cache/plugin.go
// uses miss/hit_exact and skip_key_policy (selected policies never read or store).
const CACHE_NAMESPACE_HEADER = 'x-agentcc-cache-namespace';
const CACHE_HEADER = 'x-agentcc-cache';
// The gateway posts each request log to the backend webhook; ingestion is synchronous,
// the poll only absorbs the gateway's flush interval.
const LOG_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;

type Envelope<T> = { result: T };
type Policy = { id: string; name: string; scope: string; mode: string; applied_keys: string[]; gateway_synced: boolean };
type Check = { name: string; enabled: boolean; action: string; config: Record<string, unknown>; threshold: number };
type StoredPolicy = { id: string; organization: string; name: string; description: string; scope: string; mode: string; applied_keys: string[]; checks: Check[]; is_active: boolean; runs_on_gateway: boolean };
type KeyPolicyWire = { id: string; name: string; mode: string; key_ids: string[]; checks: Record<string, { enabled: boolean; action: string; confidence_threshold: number; config?: Record<string, unknown> }> };
// guardrailChecks.js SELECTORS/selectedConfigErrors/BUILTIN_CONFIG_HELP and
// AgentccGuardrailPolicySerializer: independent invalid/valid authored examples.
const BUILTIN_CASES: Array<{ name: string; label: string; invalid: Record<string, unknown>; valid: Record<string, unknown>; error: string; help: string }> = [
  { name: 'pii-detection', label: 'PII Detection', invalid: { entities: [42] }, valid: { entities: ['email'] }, error: 'entities must be an array of supported detector names.', help: 'Omitted or empty selectors use the default detectors.' },
  { name: 'content-moderation', label: 'Content Moderation', invalid: { categories: [42] }, valid: { categories: ['toxicity'] }, error: 'categories must be an array of supported detector names.', help: 'Omitted or empty selectors use the default detectors.' },
  { name: 'secret-detection', label: 'Secret Detection', invalid: { types: [42] }, valid: { types: ['github_token'] }, error: 'types must be an array of supported detector names.', help: 'Omitted or empty selectors use the default detectors.' },
  { name: 'language-detection', label: 'Language Detection', invalid: { allowed_scripts: 'latin' }, valid: { allowed_scripts: ['latin'] }, error: 'allowed_scripts must be an array of strings.', help: 'Empty settings impose no restriction.' },
  { name: 'topic-restriction', label: 'Topic Restriction', invalid: { forbidden_topics: [{ name: 'synthetic', keywords: 'forbidden-marker' }] }, valid: { forbidden_topics: [{ name: 'synthetic', keywords: ['forbidden-marker'] }] }, error: 'forbidden_topics keywords must be a nonempty array of strings.', help: 'Empty settings impose no restriction.' },
  { name: 'input-validation', label: 'Input Validation', invalid: { deny_patterns: ['['] }, valid: { min_message_length: 0, max_message_length: 200, max_total_length: 400, deny_patterns: ['forbidden-marker'], require_patterns: ['plain'] }, error: 'deny_patterns: Pattern has an unterminated character class.', help: 'zero disables a limit.' },
];
type GatewayConfigs = { data: Record<string, { cache?: { enabled: boolean }; guardrails?: { key_policies?: KeyPolicyWire[] } }> };
// agentcc/models/request_log.py and services/log_ingestion.py: api_key_id is the
// gateway key ID, not the API key model's primary key; cache_hit is a PG boolean.
type RequestLog = { request_id: string; api_key_id: string; status_code: number; cache_hit: boolean; guardrail_results: GuardrailEntry[] | null };
type GuardrailEntry = { name: string; action: string; policy_name?: string; policy_scope?: string; mode?: string; outcome?: string; would_action?: string };

test('GW-E2E-007: an admin applies a guardrail policy to one gateway key, first monitoring and then enforcing it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-007',
    area: 'gateway',
    userGoal: 'An admin monitors and enforces a guardrail on one API key, corrects invalid keyword and built-in configurations without losing edits, and preserves cache isolation, org-wide protections and safe refusal of uninspectable selected content',
    steps: [
      'seed a local mock provider, two gateway keys and enabled organization caching with a minted cache namespace',
      'sign in through the sign-in page, then open Gateway from the sidebar, Guardrails from the Gateway panel and the Policies tab',
      'create a Secret Detection block policy for key A in Monitor mode, picking the key by name; the dialog offers no Org-wide scope',
      'send the same fake AWS-key prompt twice with key A and twice with key B: A is monitored on each uncached echo, while B repeats from the exact cache',
      'switch the policy to Enforce in the dialog; the identical key A request is refused with content_blocked and key B still gets an exact-cache echo',
      'add an org-wide Secret Detection block with caching disabled and set the key policy back to Monitor; key A is still refused',
      'create the documented key policy body through the API; an unknown key ID is refused without creating a policy',
      'try an empty Keyword Blocklist in the policy dialog, retain its inline error and correct it through Configure; the saved selected key is blocked while clean and unselected requests pass',
      'reject malformed keyword creates and updates atomically through the policy API; in the dialog, keep an edited draft when the server refuses a policy name over 255 characters, then save the corrected draft',
      'correct syntax and family-invalid JSON for PII, Content Moderation, Secret Detection, Language Detection, Topic Restriction and Input Validation, including disabled-draft re-enable refusal without policy writes',
      'save each corrected policy for its own key, verify exact persisted and pushed configuration, then reload and reopen Configure',
      'send safe text with each corrected selected key and read its unique uncached mock echo',
      'refuse a selected native Responses request with previous_response_id without releasing content, verify its blocked log, and confirm ordinary chat still works',
      'correct malformed Prompt Injection JSON through Configure to instruction_override and HIGH with unknown metadata, save the intended key, reopen and send safe text',
      'reopen the existing Content Moderation policy, retain an unreachable count of 50 without writing, correct it to 3 and reopen the same metadata',
      'reject an active API alias collision including a disabled row, save it inactive, refuse activation through Save policy and save inactive without losing either raw check',
    ],
    backendChecks: [
      'the gateway admin config carries enabled caching and the UI-saved key policy mode, block action and key A gateway key ID during the cache phase',
      'both identical key A Monitor requests return skip_key_policy and have distinct uncached logs with exactly one would_block policy result and no triggered response header',
      'unselected key B returns miss then hit_exact, and remains hit_exact after Enforce; all three exact request logs have no guardrail entry and cache_hit false, true, true',
      'after the UI Enforce save, the identical key A request gets 403 content_blocked, no choices and an uncached blocked key-policy log',
      'an org-wide block wins over a key policy in monitor mode for the same check',
      'the documented request body is accepted verbatim, and an unknown key ID returns 400 without a new agentcc_guardrail_policy row',
      'keyword correction persists exact words and the intended key in PostgreSQL and the pushed gateway config; selected matching requests are blocked while clean and unselected requests pass',
      'invalid keyword creates and updates return 400 with the exact keyword field error and no partial policy or assignment changes; a 256-character name typed in the dialog gets the server 400 name error, keeps the draft and writes nothing, and the corrected retry saves it',
      'six built-in invalid drafts make no policy write, and correction retains the exact authored configuration and intended key in the policy API and PostgreSQL',
      'all six corrected built-in policies reach the gateway with exact enabled checks, thresholds, configurations and selected gateway key IDs',
      'safe text on every corrected selected key returns the unique mock echo without a guardrail trigger or cache reuse',
      'a native Responses request with uninspectable selected input returns input_guardrail_unsupported without content and records the exact blocked selected-policy request',
      'Prompt Injection invalid drafts make no policy write; correction preserves exact HIGH sensitivity, supported category, unknown metadata and intended key in API, PostgreSQL, pushed config and reopened JSON, with a safe uncached echo',
      'an unreachable Content Moderation count retains the draft without writing; correcting it to 3 preserves the existing policy, key and metadata in API, PostgreSQL, pushed config and reopened JSON',
      'an active alias collision including a disabled duplicate returns 400 without a row; inactive API save and UI activation refusal preserve both raw checks, and inactive UI save retains their exact options in API and PostgreSQL',
    ],
  }),
}, async ({ page, probe }, testInfo) => {
  test.setTimeout(4_380_000);
  // Original12: 1260s + six families x four UI_READY groups 1440s
  // + batched config push 60s + refusal log flush 60s + headroom 60s = 2880s.
  // Checks13–15: eleven UI_READY groups 660s + two config pushes 120s
  // + API/navigation headroom 120s = 900s more = 3780s.
  // Sign-in and the sidebar path: eight UI_READY groups 480s; the name correction
  // in step 9: two more UI_READY groups 120s; finite whole-flow ceiling 4380s.
  // An organization of this test's own, so its policies and org-wide block never reach
  // other specs on the worker's shared actor (as GW-E2E-004 does). Its user signs in
  // through the sign-in page; the browser starts with no session.
  const accounts = await request.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(accounts, `gw-keypol-${testInfo.workerIndex}`);
  await actor.api.post(ORG_SETUP, { org_name: `e2e-gw-keypol-${testInfo.workerIndex}-org-${Date.now().toString(36)}` });
  const blockedURLs: string[] = [];
  // journey: aborts third-party hosts only (analytics, fonts); the app's own hosts continue unanswered.
  await page.context().route('**/*', route => {
    const host = new URL(route.request().url()).hostname;
    if (['localhost', '127.0.0.1', 'backend', 'frontend', 'mock-llm', 'agentcc-gateway'].includes(host)) return route.continue();
    blockedURLs.push(route.request().url());
    return route.abort();
  });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const policyName = `e2e-rollout-${suffix}`;
  // gateway.e2e.yaml's `openai` entry is the managed mock (see GW-E2E-004).
  const provider = 'openai';
  // Bodies pinned from the provider credential and API key serializers.
  const credential = await actor.api.post<Envelope<{ id: string }>>('/agentcc/provider-credentials/', {
    provider_name: provider,
    credentials: { api_key: 'synthetic-local-only' },
    api_format: 'openai',
    models_list: ['gpt-4o-mini'],
  });
  type CreatedKey = { id: string; key: string; gateway_key_id: string; name: string };
  const keyA = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-key-a-${suffix}` })).result;
  const keyB = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-key-b-${suffix}` })).result;
  const cacheNamespace = `e2e-gw7-cache-${suffix}`;
  // AgentccOrgConfigWriteSerializer creates a new immutable config version;
  // org_config_defaults.py pins TTL in seconds and max_entries.
  const cacheConfig = await actor.api.post<Envelope<{ id: string }>>(CONFIGS, {
    cache: { enabled: true, default_ttl: 1800, max_entries: 10000 },
    change_description: `${policyName}-cache`,
  });
  await testInfo.attach('seeded-ids', {
    body: JSON.stringify({ organization: actor.organizationId, provider: credential.result.id, keyA: keyA.id, keyAGateway: keyA.gateway_key_id, keyB: keyB.id, keyBGateway: keyB.gateway_key_id, policyName, cacheNamespace, cacheConfig: cacheConfig.result.id }),
    contentType: 'application/json',
  });
  const requestIds: Record<string, string> = {};
  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  try {
    const prompt = `${policyName} deploy with ${AWS_KEY}`;
    const send = async (label: string, key: CreatedKey) => {
      const res = await gateway.post('/v1/chat/completions', {
        headers: { Authorization: `Bearer ${key.key}`, [CACHE_NAMESPACE_HEADER]: cacheNamespace },
        data: { model: `${provider}/gpt-4o-mini`, messages: [{ role: 'user', content: prompt }] },
      });
      const id = res.headers()[REQUEST_ID_HEADER];
      if (!id) {
        await testInfo.attach('missing-request-id', {
          contentType: 'application/json',
          body: JSON.stringify({ label, status: res.status(), headerNames: Object.keys(res.headers()), errorCode: (await res.json()).error?.code }),
        });
      }
      expect(id).toBeTruthy();
      expect(Object.values(requestIds)).not.toContain(id);
      requestIds[label] = id;
      return res;
    };
    const expectEcho = async (res: APIResponse) => {
      expect(res.status(), await res.text()).toBe(200);
      expect((await res.json()).choices[0].message.content).toBe(`echo: ${prompt}`);
      expect(res.headers()[TRIGGERED_HEADER]).toBeUndefined();
    };
    const expectBlocked = async (res: APIResponse) => {
      expect(res.status(), await res.text()).toBe(403);
      expect(await res.json()).toMatchObject({ error: { code: 'content_blocked' } });
      expect(await res.json()).not.toHaveProperty('choices');
    };
    // Batch by the exact response IDs: one flush budget, exact row set and state,
    // not a count that could pass on another request or a missing monitoring result.
    const expectLogs = async (expected: Array<Omit<RequestLog, 'guardrail_results'> & { guardrail_results: unknown[] }>) => {
      const ids = expected.map(row => row.request_id).sort();
      await expect.poll(async () => {
        const rows = await probe.pg<RequestLog>(
          'SELECT request_id, api_key_id, status_code, cache_hit, guardrail_results FROM agentcc_request_log WHERE organization_id = $1 AND request_id = ANY($2::text[]) ORDER BY request_id',
          [actor.organizationId, ids],
        );
        return rows.map(row => ({ ...row, guardrail_results: row.guardrail_results ?? [] }));
      }, LOG_VISIBLE).toEqual([...expected].sort((a, b) => a.request_id.localeCompare(b.request_id)));
    };
    const pushedPolicy = async (expected: { mode: string; cacheEnabled: boolean }) => {
      await expect.poll(async () => {
        const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
        expect(res.status()).toBe(200);
        const wire = await res.json() as GatewayConfigs;
        const org = wire.data[actor.organizationId];
        const found = org?.guardrails?.key_policies?.find(p => p.name === policyName);
        return found ? { mode: found.mode, key_ids: found.key_ids, action: found.checks['secret-detection']?.action, cacheEnabled: org.cache?.enabled } : null;
      }, POLL.ASYNC_JOB).toEqual({ mode: expected.mode, key_ids: [keyA.gateway_key_id], action: 'block', cacheEnabled: expected.cacheEnabled });
    };
    const savePolicy = async (current: Page) => {
      const saved = current.waitForResponse(res => res.url().includes(POLICIES) && ['POST', 'PATCH'].includes(res.request().method()), { timeout: UI_READY });
      await current.getByRole('button', { name: 'Save policy', exact: true }).click();
      const res = await saved;
      expect(res.status()).toBe(200);
      return (await res.json() as Envelope<Policy>).result;
    };
    // Once signed in and on the Policies tab (step 1), each later section starts from a
    // reload of that tab, as a customer refreshes the page: open dialogs close, and the
    // list (cached 30 s, useGuardrailPolicies.js staleTime) is read again, so policies
    // created through the API appear.
    const refreshPolicies = async () => {
      await page.reload();
      expect(new URL(page.url()).pathname).toBe(POLICIES_ROUTE);
    };
    const editMode = async (mode: 'Enforce' | 'Monitor (log only)') => {
      await refreshPolicies();
      await page.getByRole('button', { name: `Actions for ${policyName}`, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: 'Edit' }).click();
      const dialog = page.getByTestId('guardrail-policy-dialog');
      await dialog.getByRole('radio', { name: mode, exact: true }).check();
      return savePolicy(page);
    };

    // 1. Sign in through the sign-in page, reach Policies from the sidebar, and create
    // the policy from the UI: Secret Detection block, key A, Monitor.
    await signInThroughPage(page, actor);
    // The organization setup above is complete, so sign-in lands inside the dashboard.
    await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    // config-navigation.jsx useNavData: "Gateway" is a main sidebar link
    // (nav-section/vertical/nav-item.jsx renders it as a router link).
    await page.getByRole('link', { name: 'Gateway', exact: true }).click({ timeout: UI_READY });
    await expect(page).toHaveURL(new RegExp(`${GATEWAY_ROUTE}$`), { timeout: UI_READY });
    // config-navigation.jsx useNavGatewayData lists Guardrails in the Gateway panel;
    // layouts/dashboard/index.jsx renders that panel before the page content, so the
    // panel entry is the first exact "Guardrails" text.
    await page.getByText('Guardrails', { exact: true }).first().click({ timeout: UI_READY });
    await expect(page).toHaveURL(new RegExp(`${GUARDRAILS_ROUTE}$`), { timeout: UI_READY });
    // GuardrailManagementSection.jsx TAB_LABELS: the Policies tab.
    await page.getByRole('tab', { name: 'Policies', exact: true }).click({ timeout: UI_READY });
    await expect(page).toHaveURL(new RegExp(`${POLICIES_ROUTE}$`), { timeout: UI_READY });
    await page.getByRole('button', { name: 'New policy', exact: true }).first().click({ timeout: UI_READY });
    const dialog = page.getByTestId('guardrail-policy-dialog');
    await expect(dialog).toBeVisible({ timeout: UI_READY });
    await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(policyName);
    // The tab manages key policies only: there is no Org-wide scope to pick.
    await expect(dialog.getByRole('radio', { name: 'Org-wide' })).toHaveCount(0);
    const picker = dialog.getByRole('combobox', { name: 'API keys' });
    await picker.click();
    await picker.fill(keyA.name);
    // The option shows the key's name and prefix, never its secret.
    const option = page.getByRole('option', { name: new RegExp(`^${keyA.name} \\(`) });
    await expect(option).toBeVisible({ timeout: UI_READY });
    await expect(option).not.toContainText(keyA.key);
    await option.click();
    await dialog.getByRole('radio', { name: 'Monitor (log only)', exact: true }).check();
    await dialog.getByRole('checkbox', { name: 'Secret Detection' }).check();
    await expect(dialog.getByRole('combobox', { name: 'Secret Detection action' })).toHaveText('Block');
    const created = await savePolicy(page);
    expect(created).toMatchObject({ name: policyName, scope: 'key', mode: 'monitor', applied_keys: [keyA.id] });
    await expect(page.getByTestId(`guardrail-policy-row-${created.id}`)).toContainText('Monitor', { timeout: UI_READY });

    await testInfo.attach('policy-id', { body: JSON.stringify({ policy: created.id }), contentType: 'application/json' });
    // 2. Both cache opt-in and the policy reach the gateway.
    await pushedPolicy({ mode: 'monitor', cacheEnabled: true });

    // 3. Selected policies always bypass caches, even Monitor: both identical
    // requests execute upstream and produce fresh monitoring evidence.
    const monitoredA = await send('A1', keyA);
    await expectEcho(monitoredA);
    expect(monitoredA.headers()[CACHE_HEADER]).toBe('skip_key_policy');
    const repeatedA = await send('A2', keyA);
    await expectEcho(repeatedA);
    expect(repeatedA.headers()[CACHE_HEADER]).toBe('skip_key_policy');

    // 4. Key B is outside the policy and still benefits from exact caching.
    const monitoredB = await send('B1', keyB);
    await expectEcho(monitoredB);
    expect(monitoredB.headers()[CACHE_HEADER]).toBe('miss');
    const repeatedB = await send('B2', keyB);
    await expectEcho(repeatedB);
    expect(repeatedB.headers()[CACHE_HEADER]).toBe('hit_exact');

    // 5. Enforce from the same real UI controls: the identical selected request
    // cannot reuse an earlier echo; the unselected cached entry remains usable.
    expect(await editMode('Enforce')).toMatchObject({ mode: 'enforce' });
    await pushedPolicy({ mode: 'enforce', cacheEnabled: true });
    const enforcedA = await send('A3', keyA);
    await expectBlocked(enforcedA);
    expect(enforcedA.headers()[CACHE_HEADER] ?? '').not.toMatch(/^hit_/);
    const enforcedB = await send('B3', keyB);
    await expectEcho(enforcedB);
    expect(enforcedB.headers()[CACHE_HEADER]).toBe('hit_exact');
    const monitorResult = expect.objectContaining({ name: 'secret-detection', action: 'log', policy_name: policyName, policy_scope: 'key', mode: 'monitor', outcome: 'would_block', would_action: 'block' });
    await expectLogs([
      { request_id: requestIds.A1, api_key_id: keyA.gateway_key_id, status_code: 200, cache_hit: false, guardrail_results: [monitorResult] },
      { request_id: requestIds.A2, api_key_id: keyA.gateway_key_id, status_code: 200, cache_hit: false, guardrail_results: [monitorResult] },
      { request_id: requestIds.B1, api_key_id: keyB.gateway_key_id, status_code: 200, cache_hit: false, guardrail_results: [] },
      { request_id: requestIds.B2, api_key_id: keyB.gateway_key_id, status_code: 200, cache_hit: true, guardrail_results: [] },
      { request_id: requestIds.A3, api_key_id: keyA.gateway_key_id, status_code: 403, cache_hit: false, guardrail_results: [
        expect.objectContaining({ name: 'secret-detection', action: 'block', policy_name: policyName, policy_scope: 'key', mode: 'enforce', outcome: 'blocked' }),
      ] },
      { request_id: requestIds.B3, api_key_id: keyB.gateway_key_id, status_code: 200, cache_hit: true, guardrail_results: [] },
    ]);

    // 6. An org-wide block wins over the key policy in monitor mode for the same check.
    // Body pinned from GW-E2E-004's org-config seed (AgentccOrgConfigViewSet.create).
    await actor.api.post(CONFIGS, {
      guardrails: { pipeline_mode: 'parallel', checks: { 'secret-detection': { enabled: true, action: 'block', confidence_threshold: 0.5 } } },
      change_description: `${policyName}-org-block`,
    });
    expect(await editMode('Monitor (log only)')).toMatchObject({ mode: 'monitor' });
    // Omitted cache uses the serializer's disabled default: this tail preserves
    // org-wide precedence coverage, not an org-wide cache-invalidation claim.
    await pushedPolicy({ mode: 'monitor', cacheEnabled: false });
    const orgBlockedA = await send('A4', keyA);
    await expectBlocked(orgBlockedA);
    await expectLogs([
      { request_id: requestIds.A4, api_key_id: keyA.gateway_key_id, status_code: 403, cache_hit: false, guardrail_results: [
        expect.objectContaining({ name: 'secret-detection', action: 'block', policy_scope: 'org', outcome: 'blocked' }),
      ] },
    ]);

    // 7. The documented API body works as written; an unknown key ID is refused and saves nothing.
    const docsApi = await newBackendRequest({
      baseURL: E2E.apiUrl,
      extraHTTPHeaders: { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey },
    });
    try {
      const docsBody = (keyId: string) => ({
        name: `payments-rollout-${suffix}`,
        scope: 'key',
        mode: 'monitor',
        applied_keys: [keyId],
        checks: [
          { name: 'secret-detection', enabled: true, action: 'block' },
          { name: 'pii-detection', enabled: true, action: 'log', config: { remediation: 'redact' } },
        ],
      });
      const count = async () => Number((await probe.pg<{ n: string }>(
        'SELECT count(*) AS n FROM agentcc_guardrail_policy WHERE organization_id = $1',
        [actor.organizationId],
      ))[0].n);
      const before = await count();
      const unknown = await docsApi.post(POLICIES, { data: docsBody('00000000-0000-4000-8000-000000000000') });
      expect(unknown.status(), await unknown.text()).toBe(400);
      expect(await count()).toBe(before);
      const docs = await docsApi.post(POLICIES, { data: docsBody(keyB.id) });
      expect(docs.status(), await docs.text()).toBe(200);
      const docsPolicy = (await docs.json() as Envelope<Policy>).result;
      expect(docsPolicy).toMatchObject({ scope: 'key', mode: 'monitor', applied_keys: [keyB.id] });
      const enforced = await docsApi.patch(`${POLICIES}${docsPolicy.id}/`, { data: { mode: 'enforce' } });
      expect(enforced.status(), await enforced.text()).toBe(200);
      expect((await enforced.json() as Envelope<Policy>).result.mode).toBe('enforce');
      expect(await count()).toBe(before + 1);

      // 8. Keyword validation/recovery is part of the same selected-key rollout.
      // Keep the previous cache/org assertions intact; these prompts contain no secret.
      // PolicyDialog.jsx and guardrailChecks.js pin the controls and validation text.
      const keywordName = `e2e-gw7-keyword-${suffix}`;
      const keyword = `e2e-keyword-${suffix}`;
      const keywordDescription = `e2e-keyword-description-${suffix}`;
      const keywordKey = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-keyword-key-${suffix}` })).result;
      const keywordConfig = { words: [keyword], max_matches: 1 };
      const keywordChecks = [{ name: 'keyword-blocklist', enabled: true, action: 'block', config: keywordConfig, threshold: 0.8 }];
      const screenshot = async (name: string) => {
        const path = testInfo.outputPath(`${name}.png`);
        await page.screenshot({ path, fullPage: true, animations: 'disabled', mask: [page.locator('.MuiAutocomplete-root')] });
        await testInfo.attach(name, { path, contentType: 'image/png' });
      };
      await refreshPolicies();
      await page.getByRole('button', { name: 'New policy', exact: true }).first().click({ timeout: UI_READY });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(keywordName);
      await dialog.getByRole('textbox', { name: 'Description', exact: true }).fill(keywordDescription);
      await picker.fill(keywordKey.name);
      await page.getByRole('option', { name: new RegExp(`^${keywordKey.name} \\(`) }).click({ timeout: UI_READY });
      await dialog.getByRole('radio', { name: 'Enforce', exact: true }).check();
      await dialog.getByRole('checkbox', { name: 'Keyword Blocklist', exact: true }).check();
      const writes: string[] = [];
      const observeWrite = (req: import('@playwright/test').Request) => {
        if (new URL(req.url()).pathname === POLICIES && req.method() === 'POST') writes.push(req.method());
      };
      page.on('request', observeWrite);
      try {
        await page.getByRole('button', { name: 'Save policy', exact: true }).click();
        await expect(dialog.getByText('Keyword Blocklist: Enter words as a nonempty array of strings. Open Configure to correct it, or disable the check.', { exact: true })).toBeVisible({ timeout: UI_READY });
        await expect(dialog.getByRole('textbox', { name: 'Name', exact: true })).toHaveValue(keywordName, { timeout: UI_READY });
        expect(writes).toEqual([]);
        await screenshot('keyword-empty-validation');
      } finally {
        page.off('request', observeWrite);
      }
      await dialog.getByRole('button', { name: 'Configure', exact: true }).click({ timeout: UI_READY });
      await page.getByRole('textbox', { name: 'Blocked Keywords', exact: true }).fill(keyword);
      // max_matches=1 gives one exact match confidence 1, above the UI threshold .8.
      await page.getByRole('spinbutton', { name: 'Max matches', exact: true }).fill('1');
      await screenshot('keyword-configured');
      await page.getByRole('button', { name: 'Save', exact: true }).click();
      const keywordPolicy = await savePolicy(page);
      expect(keywordPolicy).toMatchObject({ name: keywordName, mode: 'enforce', scope: 'key', applied_keys: [keywordKey.id], gateway_synced: true });
      await testInfo.attach('keyword-seeded-ids', { contentType: 'application/json', body: JSON.stringify({ policy: keywordPolicy.id, key: keywordKey.id, gatewayKey: keywordKey.gateway_key_id, keywordName, keyword }) });
      // Serializer and model fields, not a list-count proxy for the saved state.
      const storedKeyword = () => probe.pg<{ name: string; description: string; scope: string; mode: string; applied_keys: string[]; checks: unknown[]; is_active: boolean; runs_on_gateway: boolean }>(
        'SELECT name, description, scope, mode, applied_keys, checks, is_active, runs_on_gateway FROM agentcc_guardrail_policy WHERE id=$1 AND organization_id=$2 AND deleted=false',
        [keywordPolicy.id, actor.organizationId],
      );
      const expectedKeyword = { name: keywordName, description: keywordDescription, scope: 'key', mode: 'enforce', applied_keys: [keywordKey.id], checks: keywordChecks, is_active: true, runs_on_gateway: true };
      await expect.poll(storedKeyword, POLL.ASYNC_JOB).toEqual([expectedKeyword]);
      await expect.poll(async () => {
        const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
        expect(res.status()).toBe(200);
        const wire = await res.json() as GatewayConfigs;
        const policy = wire.data[actor.organizationId]?.guardrails?.key_policies?.find(p => p.id === keywordPolicy.id);
        return policy ? { mode: policy.mode, key_ids: policy.key_ids, check: policy.checks['keyword-blocklist'] } : null;
      }, POLL.ASYNC_JOB).toEqual({ mode: 'enforce', key_ids: [keywordKey.gateway_key_id], check: expect.objectContaining({ action: 'block', config: { words: [keyword], max_matches: 1 } }) });
      const keywordRequest = async (key: CreatedKey, content: string) => gateway.post('/v1/chat/completions', {
        headers: { Authorization: `Bearer ${key.key}` },
        data: { model: `${provider}/gpt-4o-mini`, messages: [{ role: 'user', content }] },
      });
      await expectBlocked(await keywordRequest(keywordKey, keyword));
      for (const [key, content] of [[keyA, keyword], [keywordKey, `e2e-clean-${suffix}`]] as const) {
        const res = await keywordRequest(key, content);
        expect(res.status(), await res.text()).toBe(200);
        expect((await res.json()).choices[0].message.content).toBe(`echo: ${content}`);
      }

      // 9. DRF rejects malformed writes before changing any policy/assignment fields.
      // The dialog's own checks stop a malformed keyword list before any request (step 8),
      // so the server's exact keyword error is read here, in the API lane.
      const malformedChecks = [{ ...keywordChecks[0], config: { words: keyword } }];
      // AgentccGuardrailPolicySerializer._validate_builtin_checks_before_running;
      // GeneralMethods.bad_request keeps serializer field errors under details.
      const malformedKeywordError = { checks: ['Check at index 0 (keyword-blocklist): words must be a non-empty array of non-blank strings'] };
      const beforeInvalid = await count();
      const invalidCreate = await docsApi.post(POLICIES, { data: { ...expectedKeyword, name: `${keywordName}-invalid`, checks: malformedChecks } });
      expect(invalidCreate.status(), await invalidCreate.text()).toBe(400);
      expect((await invalidCreate.json()).details).toEqual(malformedKeywordError);
      expect(await count()).toBe(beforeInvalid);
      const invalidPatch = await docsApi.patch(`${POLICIES}${keywordPolicy.id}/`, { data: {
        description: `${keywordDescription}-rejected`, applied_keys: [keyA.id], checks: malformedChecks,
      } });
      expect(invalidPatch.status(), await invalidPatch.text()).toBe(400);
      expect((await invalidPatch.json()).details).toEqual(malformedKeywordError);
      expect((await storedKeyword())[0].description).toBe(keywordDescription);
      expect(await storedKeyword()).toEqual([expectedKeyword]);

      // In the dialog, a server refusal a customer can reach: a name over the model's
      // 255-character limit, which only the server checks (PolicyDialog.save checks an
      // empty or reserved name only). The dialog keeps the edited draft and writes nothing.
      await refreshPolicies();
      await page.getByRole('button', { name: `Actions for ${keywordName}`, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
      const draftDescription = `${keywordDescription}-corrected`;
      const nameBox = dialog.getByRole('textbox', { name: 'Name', exact: true });
      await dialog.getByRole('textbox', { name: 'Description', exact: true }).fill(draftDescription);
      // AgentccGuardrailPolicy.name max_length=255; DRF's CharField max_length message,
      // shown as the Name field's helper text from details.name.
      const overlongName = keywordName.padEnd(256, 'x');
      await nameBox.fill(overlongName);
      const policyURL = `${E2E.apiUrl}${POLICIES}${keywordPolicy.id}/`;
      const rejected = page.waitForResponse(res => res.url() === policyURL && res.request().method() === 'PATCH', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Save policy', exact: true }).click();
      expect((await rejected).status()).toBe(400);
      await expect(dialog.getByText('Ensure this field has no more than 255 characters.', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(nameBox).toHaveValue(overlongName, { timeout: UI_READY });
      await expect(dialog.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(draftDescription, { timeout: UI_READY });
      expect(await storedKeyword()).toEqual([expectedKeyword]);
      await screenshot('keyword-server-validation');
      await nameBox.fill(keywordName);
      // The real validation toast can cover this footer and pause on hover.
      // Use normal keyboard activation, never force-click through the overlay.
      const retrySave = page.getByRole('button', { name: 'Save policy', exact: true });
      await expect(retrySave).toBeVisible({ timeout: UI_READY });
      await expect(retrySave).toBeEnabled({ timeout: UI_READY });
      await retrySave.focus();
      await expect(retrySave).toBeFocused({ timeout: UI_READY });
      const correctedResponse = page.waitForResponse(res => res.url() === policyURL && res.request().method() === 'PATCH', { timeout: UI_READY });
      await retrySave.press('Enter');
      const corrected = await correctedResponse;
      expect(corrected.status()).toBe(200);
      expect((await corrected.json() as Envelope<Policy>).result).toMatchObject({ id: keywordPolicy.id, name: keywordName, gateway_synced: true, applied_keys: [keywordKey.id] });
      expect(await storedKeyword()).toEqual([{ ...expectedKeyword, description: draftDescription }]);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expect(page.getByTestId(`guardrail-policy-row-${keywordPolicy.id}`)).toBeVisible({ timeout: UI_READY });
      await screenshot('keyword-recovered');

      // Checks 9–11: independent selected keys keep each corrected family observable.
      // No malformed draft is sent to the server; disabling only saves it locally.
      const correctedFamilies: Array<{ item: typeof BUILTIN_CASES[number]; key: CreatedKey; stored: StoredPolicy }> = [];
      for (const item of BUILTIN_CASES) {
        const name = `e2e-gw7-${item.name}-${suffix}`;
        const description = `e2e-description-${item.name}-${suffix}`;
        const key = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-${item.name}-key-${suffix}` })).result;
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
            await refreshPolicies();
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
            await screenshot(`${item.name}-invalid-draft`);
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
            await screenshot(`${item.name}-parent-refusal`);
          }, { timeout: UI_READY });

          let saved: Policy;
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
            const detail = (await actor.api.get<Envelope<StoredPolicy>>(`${POLICIES}${saved.id}/`)).result;
            const actual = { id: detail.id, organization: detail.organization, name: detail.name, description: detail.description, scope: detail.scope, mode: detail.mode, applied_keys: detail.applied_keys, checks: detail.checks, is_active: detail.is_active, runs_on_gateway: detail.runs_on_gateway };
            expect(actual, 'check 9: exact persisted API configuration').toEqual(expectedPersisted);
            const rows = await probe.pg<StoredPolicy>('SELECT id, organization_id AS organization, name, description, scope, mode, applied_keys, checks, is_active, runs_on_gateway FROM agentcc_guardrail_policy WHERE id=$1 AND organization_id=$2 AND deleted=false', [saved.id, actor.organizationId]);
            expect(rows, 'check 9: exact persisted PostgreSQL configuration').toEqual([expectedPersisted]);
            correctedFamilies.push({ item, key, stored: expected });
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
            await screenshot(`${item.name}-saved-reopened`);
            expect(familyWrites).toEqual(['POST']);
          }, { timeout: UI_READY });
        } finally {
          page.off('request', observeFamilyWrite);
        }
      }

      // config_push._project_key_check maps threshold -> confidence_threshold.
      // The admin response is projected to only this flow's policies, never attached raw.
      const expectedPushed = correctedFamilies.map(({ item, key, stored }) => ({
        id: stored.id, name: stored.name, mode: 'enforce', key_ids: [key.gateway_key_id],
        checks: { [item.name]: { enabled: true, action: 'block', confidence_threshold: 0.8, config: stored.checks[0].config } },
      })).sort((a, b) => a.id.localeCompare(b.id));
      await expect.poll(async () => {
        const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
        expect(res.status()).toBe(200);
        const wire = await res.json() as GatewayConfigs;
        const ids = new Set(correctedFamilies.map(family => family.stored.id));
        return wire.data[actor.organizationId]?.guardrails?.key_policies?.filter(policy => ids.has(policy.id))
          .map(({ id, name, mode, key_ids, checks }) => ({ id, name, mode, key_ids, checks }))
          .sort((a, b) => a.id.localeCompare(b.id));
      }, { ...POLL.ASYNC_JOB, message: 'check 10: exact pushed configuration and assignment' }).toEqual(expectedPushed);
      for (const { item, key } of correctedFamilies) {
        const content = `plain calm message ${item.name} ${suffix}`;
        const res = await keywordRequest(key, content);
        expect(res.status(), await res.text()).toBe(200);
        expect((await res.json()).choices[0].message.content, 'check 11: exact safe selected-key echo').toBe(`echo: ${content}`);
        expect(res.headers()[TRIGGERED_HEADER]).toBeUndefined();
        expect(res.headers()[CACHE_HEADER]).toBe('skip_key_policy');
        const id = res.headers()[REQUEST_ID_HEADER];
        expect(id).toBeTruthy();
        expect(Object.values(requestIds)).not.toContain(id);
        requestIds[`safe-${item.name}`] = id;
      }

      // handlers_inspection_r3_test.go responses-reference and guardrail_text.go:
      // history behind previous_response_id cannot be completely inspected locally.
      const refused = await gateway.post('/v1/responses', {
        headers: { Authorization: `Bearer ${keywordKey.key}` },
        data: { model: `${provider}/gpt-4o-mini`, input: `plain native ${suffix}`, previous_response_id: `e2e-prior-${suffix}` },
      });
      expect(refused.status(), await refused.text()).toBe(403);
      const refusal = await refused.json();
      expect(refusal.error.code, 'check 12: native selected-input refusal').toBe('input_guardrail_unsupported');
      expect(refusal).not.toHaveProperty('output');
      expect(refusal).not.toHaveProperty('choices');
      const refusedId = refused.headers()[REQUEST_ID_HEADER];
      expect(refusedId).toBeTruthy();
      expect(Object.values(requestIds)).not.toContain(refusedId);
      requestIds.nativeRefusal = refusedId;
      await expectLogs([{ request_id: refusedId, api_key_id: keywordKey.gateway_key_id, status_code: 403, cache_hit: false, guardrail_results: [
        expect.objectContaining({ name: 'keyword-blocklist', action: 'block', policy_name: keywordName, policy_scope: 'key', mode: 'enforce', outcome: 'blocked' }),
      ] }]);
      const afterContent = `plain after refusal ${suffix}`;
      const after = await keywordRequest(keywordKey, afterContent);
      expect(after.status(), await after.text()).toBe(200);
      expect((await after.json()).choices[0].message.content).toBe(`echo: ${afterContent}`);
      expect(after.headers()[TRIGGERED_HEADER]).toBeUndefined();
      expect(after.headers()[CACHE_HEADER]).toBe('skip_key_policy');

      // Checks13–15 extend, rather than replace, the original twelve anchors above.
      // Wire fields: AgentccGuardrailPolicySerializer; SQL: AgentccGuardrailPolicy.
      const storedR4 = (id: string) => probe.pg<StoredPolicy>(
        'SELECT id, organization_id AS organization, name, description, scope, mode, applied_keys, checks, is_active, runs_on_gateway FROM agentcc_guardrail_policy WHERE id=$1 AND organization_id=$2 AND deleted=false',
        [id, actor.organizationId],
      );
      const expectStoredR4 = async (expected: StoredPolicy, check: number) => {
        const detail = (await actor.api.get<Envelope<StoredPolicy>>(`${POLICIES}${expected.id}/`)).result;
        const actual = { id: detail.id, organization: detail.organization, name: detail.name, description: detail.description, scope: detail.scope, mode: detail.mode, applied_keys: detail.applied_keys, checks: detail.checks, is_active: detail.is_active, runs_on_gateway: detail.runs_on_gateway };
        expect(actual, `check ${check}: exact persisted API configuration`).toEqual(expected);
        expect(await storedR4(expected.id), `check ${check}: exact persisted PostgreSQL configuration`).toEqual([expected]);
      };
      // config_push._project_key_check preserves config and maps the outer threshold.
      const expectPushedR4 = async (stored: StoredPolicy, key: CreatedKey, check: number) => {
        await expect.poll(async () => {
          const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
          expect(res.status()).toBe(200);
          const wire = await res.json() as GatewayConfigs;
          const policy = wire.data[actor.organizationId]?.guardrails?.key_policies?.find(item => item.id === stored.id);
          return policy ? { id: policy.id, name: policy.name, mode: policy.mode, key_ids: policy.key_ids, checks: policy.checks } : null;
        }, { ...POLL.ASYNC_JOB, message: `check ${check}: exact pushed configuration and assignment` }).toEqual({
          id: stored.id, name: stored.name, mode: 'enforce', key_ids: [key.gateway_key_id],
          checks: Object.fromEntries(stored.checks.map(item => [item.name, { enabled: item.enabled, action: item.action, confidence_threshold: item.threshold, config: item.config }])),
        });
      };
      const parentR4 = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Name', exact: true }) });
      const r4Writes: string[] = [];
      const observeR4Write = (req: import('@playwright/test').Request) => {
        if (new URL(req.url()).pathname.startsWith(POLICIES) && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(req.method())) r4Writes.push(req.method());
      };
      page.on('request', observeR4Write);
      try {
        // 13. injection.New/defaultDetectors and guardrailChecks.js SELECTORS:
        // instruction_override is supported; sensitivity is case-insensitive, not coerced on save.
        const injectionName = `e2e-gw7-r4-injection-${suffix}`;
        const injectionDescription = `e2e-r4-injection-description-${suffix}`;
        const injectionMarker = `e2e-config-r4-injection-${suffix}`;
        const injectionKey = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-r4-injection-key-${suffix}` })).result;
        await testInfo.attach('r4-injection-seeded-key', { contentType: 'application/json', body: JSON.stringify({ organization: actor.organizationId, key: injectionKey.id, gatewayKey: injectionKey.gateway_key_id, name: injectionName, marker: injectionMarker }) });
        const injectionMetadata = { marker: injectionMarker, keep: [1, 'plain'] };
        const injectionConfig = { categories: ['instruction_override'], sensitivity: 'HIGH', synthetic_note: injectionMetadata };
        const injectionEditor = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Prompt Injection configuration (JSON)', exact: true }) });
        const injectionJson = injectionEditor.getByRole('textbox', { name: 'Prompt Injection configuration (JSON)', exact: true });
        await test.step('check 13: open Prompt Injection and retain malformed JSON', async () => {
          await refreshPolicies();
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
          await screenshot('r4-injection-invalid-draft');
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
          await expectStoredR4(expected, 13);
          return expected;
        }, { timeout: UI_READY });
        await expectPushedR4(injectionStored, injectionKey, 13);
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
          await screenshot('r4-injection-saved-reopened');
        }, { timeout: UI_READY });
        const injectionContent = `plain calm message r4 injection ${suffix}`;
        const injectionEcho = await keywordRequest(injectionKey, injectionContent);
        expect(injectionEcho.status(), await injectionEcho.text()).toBe(200);
        expect((await injectionEcho.json()).choices[0].message.content, 'check 13: exact safe selected-key echo').toBe(`echo: ${injectionContent}`);
        expect(injectionEcho.headers()[TRIGGERED_HEADER]).toBeUndefined();
        expect(injectionEcho.headers()[CACHE_HEADER]).toBe('skip_key_policy');
        const injectionRequestId = injectionEcho.headers()[REQUEST_ID_HEADER];
        expect(injectionRequestId).toBeTruthy();
        expect(Object.values(requestIds)).not.toContain(injectionRequestId);
        requestIds.r4InjectionSafe = injectionRequestId;

        // 14. Reuse the original Content Moderation policy and its unknown metadata.
        // guardrailChecks.js moderationErrors: toxicity has15 phrases; 15/50 < outer .8.
        const moderation = correctedFamilies.find(family => family.item.name === 'content-moderation')!;
        const moderationConfig = { ...moderation.stored.checks[0].config, categories: ['toxicity'], category_threshold: 3 };
        const moderationEditor = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Content Moderation configuration (JSON)', exact: true }) });
        const moderationJson = moderationEditor.getByRole('textbox', { name: 'Content Moderation configuration (JSON)', exact: true });
        r4Writes.length = 0;
        await test.step('check 14: reopen the existing Content Moderation configuration', async () => {
          await refreshPolicies();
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
          await expectStoredR4(moderation.stored, 14);
          await screenshot('r4-moderation-unreachable-draft');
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
          await expectStoredR4(expected, 14);
          return expected;
        }, { timeout: UI_READY });
        await expectPushedR4(moderationStored, moderation.key, 14);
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
          await screenshot('r4-moderation-saved-reopened');
        }, { timeout: UI_READY });

        // 15. Serializer duplicate_check_identity includes disabled aliases. The
        // PolicyDialog rejects at Save, not toggle time; inactive saves keep raw rows.
        const collisionName = `e2e-gw7-r4-collision-${suffix}`;
        const collisionKey = (await actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-r4-collision-key-${suffix}` })).result;
        const collisionChecks: Check[] = [
          { name: 'pii-detector', enabled: true, action: 'block', threshold: 0.8, config: { entities: ['email'], remediation: 'redact', synthetic_note: { marker: `e2e-r4-alias-${suffix}`, keep: [1, 'plain'] } } },
          { name: 'pii-detection', enabled: false, action: 'log', threshold: 0.6, config: { entities: ['phone'], remediation: 'mask', synthetic_note: { marker: `e2e-r4-canonical-${suffix}`, keep: [2, 'plain'] } } },
        ];
        const collisionBody = { name: collisionName, description: `e2e-r4-collision-description-${suffix}`, scope: 'key', mode: 'enforce', applied_keys: [collisionKey.id], checks: collisionChecks, is_active: true };
        await testInfo.attach('r4-collision-seeded-key', { contentType: 'application/json', body: JSON.stringify({ organization: actor.organizationId, key: collisionKey.id, gatewayKey: collisionKey.gateway_key_id, name: collisionName }) });
        const beforeCollision = await count();
        const collisionRejected = await docsApi.post(POLICIES, { data: collisionBody });
        // FALLIBILITY-15: change only this expected status 400 -> 200; request stays active.
        expect(collisionRejected.status(), 'check 15: active alias collision rejection').toBe(400);
        // GeneralMethods.bad_request retains serializer field errors under details.
        expect((await collisionRejected.json()).details).toEqual({ checks: ['Duplicate canonical check identities cannot run on the gateway. Remove duplicates or deactivate the policy.'] });
        expect(await count()).toBe(beforeCollision);
        expect(await probe.pg('SELECT id FROM agentcc_guardrail_policy WHERE organization_id=$1 AND name=$2', [actor.organizationId, collisionName])).toEqual([]);
        const inactiveResponse = await docsApi.post(POLICIES, { data: { ...collisionBody, is_active: false } });
        expect(inactiveResponse.status(), await inactiveResponse.text()).toBe(200);
        const inactivePolicy = (await inactiveResponse.json() as Envelope<Policy>).result;
        const collisionStored: StoredPolicy = { ...collisionBody, id: inactivePolicy.id, organization: actor.organizationId, is_active: false, runs_on_gateway: true };
        await testInfo.attach('r4-collision-policy-id', { contentType: 'application/json', body: JSON.stringify({ policy: inactivePolicy.id, key: collisionKey.id, gatewayKey: collisionKey.gateway_key_id, name: collisionName }) });
        await expectStoredR4(collisionStored, 15);
        r4Writes.length = 0;
        await test.step('check 15: open the inactive policy with both raw alias rows', async () => {
          await refreshPolicies();
          await page.getByRole('button', { name: `Actions for ${collisionName}`, exact: true }).click({ timeout: UI_READY });
          await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
          await expect(parentR4.getByRole('checkbox', { name: 'Active', exact: true })).not.toBeChecked({ timeout: UI_READY });
          await expect(parentR4.getByRole('textbox', { name: 'Name', exact: true })).toHaveValue(collisionName, { timeout: UI_READY });
          await expect(parentR4.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(collisionStored.description, { timeout: UI_READY });
          await expect(parentR4.getByText(new RegExp(`^${collisionKey.name} \\(`))).toBeVisible({ timeout: UI_READY });
        }, { timeout: UI_READY });
        await test.step('check 15: activation Save refuses duplicate canonical identities without PATCH', async () => {
          await parentR4.getByRole('checkbox', { name: 'Active', exact: true }).check();
          await parentR4.getByRole('button', { name: 'Save policy', exact: true }).click();
          await expect(parentR4.getByText('Duplicate canonical check identities cannot run. Remove duplicates using the policy API, or deactivate this policy to preserve its original checks.', { exact: true })).toBeVisible({ timeout: UI_READY });
          await expect(parentR4.getByRole('checkbox', { name: 'Active', exact: true })).toBeChecked({ timeout: UI_READY });
          expect(r4Writes).toEqual([]);
          await expectStoredR4(collisionStored, 15);
          await screenshot('r4-collision-activation-refused');
        }, { timeout: UI_READY });
        await test.step('check 15: inactive Save preserves both original checks and options', async () => {
          await parentR4.getByRole('checkbox', { name: 'Active', exact: true }).uncheck();
          const saved = await savePolicy(page);
          expect(saved).toMatchObject({ id: inactivePolicy.id, name: collisionName, scope: 'key', mode: 'enforce', applied_keys: [collisionKey.id] });
          await expect(parentR4).toBeHidden({ timeout: UI_READY });
          expect(r4Writes).toEqual(['PATCH']);
          await expectStoredR4(collisionStored, 15);
          await expect(page.getByTestId(`guardrail-policy-row-${inactivePolicy.id}`)).toBeVisible({ timeout: UI_READY });
          await screenshot('r4-collision-inactive-preserved');
        }, { timeout: UI_READY });
      } finally {
        page.off('request', observeR4Write);
      }
    } finally {
      await docsApi.dispose();
    }
  } finally {
    await testInfo.attach('request-ids', { body: JSON.stringify({ cacheNamespace, requests: requestIds }), contentType: 'application/json' });
    await testInfo.attach('blocked-external-urls', { body: JSON.stringify(blockedURLs), contentType: 'application/json' });
    await gateway.dispose();
    await accounts.dispose();
  }
});
