import { request, type APIResponse } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
import {
  ADMIN_TOKEN,
  AWS_KEY,
  CACHE_HEADER,
  CACHE_NAMESPACE_HEADER,
  CONFIGS,
  LOG_VISIBLE,
  POLICIES,
  PROVIDER,
  PUSH_POLL,
  REQUEST_ID_HEADER,
  TRIGGERED_HEADER,
  UI_READY,
  capturePolicyScreenshot,
  openPoliciesPage,
  savePolicy,
  type Check,
  type CreatedKey,
  type Envelope,
  type GatewayConfigs,
  type Policy,
  type RequestLog,
  type StoredPolicy,
} from './key-guardrail-policy.parts';

// Companion spec key-guardrail-policy-builtins.spec.ts runs the six built-in
// JSON families (checks 9–11), Prompt Injection (check 13), and Content
// Moderation threshold correction (check 14) on separate fresh orgs in parallel.
test('GW-E2E-007: an admin applies a guardrail policy to one gateway key, first monitoring and then enforcing it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-007',
    area: 'gateway',
    userGoal: 'An admin monitors and enforces a guardrail on one API key, corrects invalid keyword and built-in configurations without losing edits, and preserves cache isolation, org-wide protections and safe refusal of uninspectable selected content',
    steps: [
      'seed a local mock provider, two gateway keys and enabled organization caching with a minted cache namespace',
      'open Guardrails Policies, create a Secret Detection block policy for key A in Monitor mode, picking the key by name; the dialog offers no Org-wide scope',
      'send the same fake AWS-key prompt twice with key A and twice with key B: A is monitored on each uncached echo, while B repeats from the exact cache',
      'switch the policy to Enforce in the dialog; the identical key A request is refused with content_blocked and key B still gets an exact-cache echo',
      'add an org-wide Secret Detection block with caching disabled and set the key policy back to Monitor; key A is still refused',
      'create the documented key policy body through the API; an unknown key ID is refused without creating a policy',
      'try an empty Keyword Blocklist in the policy dialog, retain its inline error and correct it through Configure; the saved selected key is blocked while clean and unselected requests pass',
      'reject malformed keyword creates and updates atomically; retain an edited draft on a real server validation error, then save the corrected draft',
      'correct syntax and family-invalid JSON for PII, Content Moderation, Secret Detection, Language Detection, Topic Restriction and Input Validation, including disabled-draft re-enable refusal without policy writes',
      'save each corrected policy for its own key, verify exact persisted and pushed configuration, then reload and reopen Configure',
      'send safe text with each corrected selected key and read its unique uncached mock echo',
      'refuse a selected native Responses request with previous_response_id without releasing content, verify its blocked log, and confirm ordinary chat still works',
      'correct malformed Prompt Injection JSON through Configure to instruction_override and HIGH with unknown metadata, save the intended key, reopen and send safe text',
      'reopen the existing Content Moderation policy, retain an unreachable count of 50 without writing, correct it to 3 and reopen the same metadata',
      'reject an active API alias collision including a disabled row, save it inactive, refuse activation through Save policy and save inactive without losing either raw check',
      'in that Enforce policy dialog, read both pass-through route notes, each in light and in dark',
    ],
    backendChecks: [
      'the gateway admin config carries enabled caching and the UI-saved key policy mode, block action and key A gateway key ID during the cache phase',
      'both identical key A Monitor requests return skip_key_policy and have distinct uncached logs with exactly one would_block policy result and no triggered response header',
      'unselected key B returns miss then hit_exact, and remains hit_exact after Enforce; all three exact request logs have no guardrail entry and cache_hit false, true, true',
      'after the UI Enforce save, the identical key A request gets 403 content_blocked, no choices and an uncached blocked key-policy log',
      'an org-wide block wins over a key policy in monitor mode for the same check',
      'the documented request body is accepted verbatim, and an unknown key ID returns 400 without a new agentcc_guardrail_policy row',
      'keyword correction persists exact words and the intended key in PostgreSQL and the pushed gateway config; selected matching requests are blocked while clean and unselected requests pass',
      'invalid keyword creates and updates return 400 without partial policy or assignment changes; a duplicate-name UI edit returns a real server 400 that retains the UI draft and a corrected retry saves it',
      'six built-in invalid drafts make no policy write, and correction retains the exact authored configuration and intended key in the policy API and PostgreSQL',
      'all six corrected built-in policies reach the gateway with exact enabled checks, thresholds, configurations and selected gateway key IDs',
      'safe text on every corrected selected key returns the unique mock echo without a guardrail trigger or cache reuse',
      'a native Responses request with uninspectable selected input returns input_guardrail_unsupported without content and records the exact blocked selected-policy request',
      'Prompt Injection invalid drafts make no policy write; correction preserves exact HIGH sensitivity, supported category, unknown metadata and intended key in API, PostgreSQL, pushed config and reopened JSON, with a safe uncached echo',
      'an unreachable Content Moderation count retains the draft without writing; correcting it to 3 preserves the existing policy, key and metadata in API, PostgreSQL, pushed config and reopened JSON',
      'an active alias collision including a disabled duplicate returns 400 without a row; inactive API save and UI activation refusal preserve both raw checks, and inactive UI save retains their exact options in API and PostgreSQL',
    ],
  }),
}, async ({ browser, probe }, testInfo) => {
  test.setTimeout(1_800_000);
  // Checks 1–9, 12, 15: rollout/cache/org-wide + keyword validation/recovery +
  // native Responses refusal + alias collision, with generous CI headroom.
  // An organization of this test's own, so its policies and org-wide block never reach
  // other specs on the worker's shared actor (as GW-E2E-004 does).
  const accounts = await request.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(accounts, `gw-keypol-${testInfo.workerIndex}`);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  await actor.api.post('/accounts/team/users/', { org_name: `e2e-gw7-org-${suffix}` });
  const context = await browser.newContext({ baseURL: E2E.appUrl });
  const page = await context.newPage();
  await signInThroughPage(page, actor, { timeout: UI_READY });
  const policyName = `e2e-rollout-${suffix}`;
  const cacheNamespace = `e2e-gw7-cache-${suffix}`;
  // Bodies pinned from the provider credential, API key, and org-config serializers.
  // Bounded to 4 concurrent writes across independent tables/rows.
  const [credential, keyAResp, keyBResp, cacheConfig] = await Promise.all([
    actor.api.post<Envelope<{ id: string }>>('/agentcc/provider-credentials/', {
      provider_name: PROVIDER,
      credentials: { api_key: 'synthetic-local-only' },
      api_format: 'openai',
      models_list: ['gpt-4o-mini'],
    }),
    actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-key-a-${suffix}` }),
    actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-key-b-${suffix}` }),
    // AgentccOrgConfigWriteSerializer creates a new immutable config version;
    // org_config_defaults.py pins TTL in seconds and max_entries.
    actor.api.post<Envelope<{ id: string }>>(CONFIGS, {
      cache: { enabled: true, default_ttl: 1800, max_entries: 10000 },
      change_description: `${policyName}-cache`,
    }),
  ]);
  const [keywordKeyResp, collisionKeyResp] = await Promise.all([
    actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-keyword-key-${suffix}` }),
    actor.api.post<Envelope<CreatedKey>>('/agentcc/api-keys/', { name: `e2e-r4-collision-key-${suffix}` }),
  ]);
  const keyA = keyAResp.result;
  const keyB = keyBResp.result;
  const keywordKey = keywordKeyResp.result;
  const collisionKey = collisionKeyResp.result;
  await testInfo.attach('seeded-ids', {
    body: JSON.stringify({ organization: actor.organizationId, provider: credential.result.id, keyA: keyA.id, keyAGateway: keyA.gateway_key_id, keyB: keyB.id, keyBGateway: keyB.gateway_key_id, policyName, cacheNamespace, cacheConfig: cacheConfig.result.id }),
    contentType: 'application/json',
  });
  const requestIds: Record<string, string> = {};
  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  const screenshot = (name: string) => capturePolicyScreenshot(page, testInfo, name);
  try {
    const prompt = `${policyName} deploy with ${AWS_KEY}`;
    const send = async (label: string, key: CreatedKey) => {
      const res = await gateway.post('/v1/chat/completions', {
        headers: { Authorization: `Bearer ${key.key}`, [CACHE_NAMESPACE_HEADER]: cacheNamespace },
        data: { model: `${PROVIDER}/gpt-4o-mini`, messages: [{ role: 'user', content: prompt }] },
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
      }, PUSH_POLL).toEqual({ mode: expected.mode, key_ids: [keyA.gateway_key_id], action: 'block', cacheEnabled: expected.cacheEnabled });
    };
    const editMode = async (mode: 'Enforce' | 'Monitor (log only)') => {
      await openPoliciesPage(page);
      await page.getByRole('button', { name: `Actions for ${policyName}`, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: 'Edit' }).click();
      const dialog = page.getByTestId('guardrail-policy-dialog');
      await dialog.getByRole('radio', { name: mode, exact: true }).check();
      return savePolicy(page);
    };

    // 1. Create the policy from the UI: Secret Detection block, key A, Monitor.
    await openPoliciesPage(page);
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
      const keywordConfig = { words: [keyword], max_matches: 1 };
      const keywordChecks = [{ name: 'keyword-blocklist', enabled: true, action: 'block', config: keywordConfig, threshold: 0.8 }];
      await openPoliciesPage(page);
      await page.getByRole('button', { name: 'New policy', exact: true }).first().click({ timeout: UI_READY });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(keywordName);
      await dialog.getByRole('textbox', { name: 'Description', exact: true }).fill(keywordDescription);
      await picker.fill(keywordKey.name);
      await page.getByRole('option', { name: new RegExp(`^${keywordKey.name} \\(`) }).click({ timeout: UI_READY });
      // The chosen key's chip moves the form down as it appears; a click in that
      // moment lands beside the radio.
      const enforce = dialog.getByRole('radio', { name: 'Enforce', exact: true });
      await expect(async () => { await enforce.check({ timeout: 2_000 }); }).toPass({ timeout: UI_READY });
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
      await Promise.all([
        expect.poll(storedKeyword, PUSH_POLL).toEqual([expectedKeyword]),
        expect.poll(async () => {
          const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
          expect(res.status()).toBe(200);
          const wire = await res.json() as GatewayConfigs;
          const policy = wire.data[actor.organizationId]?.guardrails?.key_policies?.find(p => p.id === keywordPolicy.id);
          return policy ? { mode: policy.mode, key_ids: policy.key_ids, check: policy.checks['keyword-blocklist'] } : null;
        }, PUSH_POLL).toEqual({ mode: 'enforce', key_ids: [keywordKey.gateway_key_id], check: expect.objectContaining({ action: 'block', config: { words: [keyword], max_matches: 1 } }) }),
      ]);
      const keywordRequest = async (key: CreatedKey, content: string) => gateway.post('/v1/chat/completions', {
        headers: { Authorization: `Bearer ${key.key}` },
        data: { model: `${PROVIDER}/gpt-4o-mini`, messages: [{ role: 'user', content }] },
      });
      await Promise.all([
        (async () => { await expectBlocked(await keywordRequest(keywordKey, keyword)); })(),
        ...([[keyA, keyword], [keywordKey, `e2e-clean-${suffix}`]] as const).map(async ([key, content]) => {
          const res = await keywordRequest(key, content);
          expect(res.status(), await res.text()).toBe(200);
          expect((await res.json()).choices[0].message.content).toBe(`echo: ${content}`);
        }),
      ]);

      // 9. DRF rejects malformed writes before changing any policy/assignment fields.
      const malformedChecks = [{ ...keywordChecks[0], config: { words: keyword } }];
      const beforeInvalid = await count();
      const invalidCreate = await docsApi.post(POLICIES, { data: { ...expectedKeyword, name: `${keywordName}-invalid`, checks: malformedChecks } });
      expect(invalidCreate.status(), await invalidCreate.text()).toBe(400);
      expect(await count()).toBe(beforeInvalid);
      const invalidPatch = await docsApi.patch(`${POLICIES}${keywordPolicy.id}/`, { data: {
        description: `${keywordDescription}-rejected`, applied_keys: [keyA.id], checks: malformedChecks,
      } });
      expect(invalidPatch.status(), await invalidPatch.text()).toBe(400);
      const storedAfterInvalid = await storedKeyword();
      expect(storedAfterInvalid[0].description).toBe(keywordDescription);
      expect(storedAfterInvalid).toEqual([expectedKeyword]);

      await openPoliciesPage(page);
      await page.getByRole('button', { name: `Actions for ${keywordName}`, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
      const draftDescription = `${keywordDescription}-corrected`;
      await dialog.getByRole('textbox', { name: 'Description', exact: true }).fill(draftDescription);
      // Submit a duplicate policy name (already owned by Check 1's rollout policy) so
      // Django rejects the real PATCH with 400 (unique_agentcc_guardrail_policy_name)
      // without any request interception, keeping the edited draft open for correction.
      const policyURL = `${E2E.apiUrl}${POLICIES}${keywordPolicy.id}/`;
      await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(policyName);
      const rejected = page.waitForResponse(res => res.url() === policyURL && res.request().method() === 'PATCH', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Save policy', exact: true }).click();
      expect((await rejected).status()).toBe(400);
      await expect(dialog.getByText(/unique_agentcc_guardrail_policy_name|already exists/i)).toBeVisible({ timeout: UI_READY });
      await expect(dialog.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(draftDescription, { timeout: UI_READY });
      expect(await storedKeyword()).toEqual([expectedKeyword]);
      await screenshot('keyword-server-validation');
      await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(keywordName);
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
      expect((await corrected.json() as Envelope<Policy>).result).toMatchObject({ id: keywordPolicy.id, gateway_synced: true, applied_keys: [keywordKey.id] });
      expect(await storedKeyword()).toEqual([{ ...expectedKeyword, description: draftDescription }]);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expect(page.getByTestId(`guardrail-policy-row-${keywordPolicy.id}`)).toBeVisible({ timeout: UI_READY });
      await screenshot('keyword-recovered');

      // 12. handlers_inspection_r3_test.go responses-reference and guardrail_text.go:
      // history behind previous_response_id cannot be completely inspected locally.
      const refused = await gateway.post('/v1/responses', {
        headers: { Authorization: `Bearer ${keywordKey.key}` },
        data: { model: `${PROVIDER}/gpt-4o-mini`, input: `plain native ${suffix}`, previous_response_id: `e2e-prior-${suffix}` },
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
      const afterContent = `plain after refusal ${suffix}`;
      await Promise.all([
        expectLogs([{ request_id: refusedId, api_key_id: keywordKey.gateway_key_id, status_code: 403, cache_hit: false, guardrail_results: [
          expect.objectContaining({ name: 'keyword-blocklist', action: 'block', policy_name: keywordName, policy_scope: 'key', mode: 'enforce', outcome: 'blocked' }),
        ] }]),
        (async () => {
          const after = await keywordRequest(keywordKey, afterContent);
          expect(after.status(), await after.text()).toBe(200);
          expect((await after.json()).choices[0].message.content).toBe(`echo: ${afterContent}`);
          expect(after.headers()[TRIGGERED_HEADER]).toBeUndefined();
          expect(after.headers()[CACHE_HEADER]).toBe('skip_key_policy');
        })(),
      ]);

      // 15. Serializer duplicate_check_identity includes disabled aliases. The
      // PolicyDialog rejects at Save, not toggle time; inactive saves keep raw rows.
      const storedR4 = (id: string) => probe.pg<StoredPolicy>(
        'SELECT id, organization_id AS organization, name, description, scope, mode, applied_keys, checks, is_active, runs_on_gateway FROM agentcc_guardrail_policy WHERE id=$1 AND organization_id=$2 AND deleted=false',
        [id, actor.organizationId],
      );
      const expectStoredR4 = async (expected: StoredPolicy, check: number) => {
        const [detailResp, rows] = await Promise.all([
          actor.api.get<Envelope<StoredPolicy>>(`${POLICIES}${expected.id}/`),
          storedR4(expected.id),
        ]);
        const detail = detailResp.result;
        const actual = { id: detail.id, organization: detail.organization, name: detail.name, description: detail.description, scope: detail.scope, mode: detail.mode, applied_keys: detail.applied_keys, checks: detail.checks, is_active: detail.is_active, runs_on_gateway: detail.runs_on_gateway };
        expect(actual, `check ${check}: exact persisted API configuration`).toEqual(expected);
        expect(rows, `check ${check}: exact persisted PostgreSQL configuration`).toEqual([expected]);
      };
      const parentR4 = page.getByRole('dialog').filter({ has: page.getByRole('textbox', { name: 'Name', exact: true }) });
      const r4Writes: string[] = [];
      const observeR4Write = (req: import('@playwright/test').Request) => {
        if (new URL(req.url()).pathname.startsWith(POLICIES) && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(req.method())) r4Writes.push(req.method());
      };
      page.on('request', observeR4Write);
      try {
        const collisionName = `e2e-gw7-r4-collision-${suffix}`;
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
          await openPoliciesPage(page, { refresh: true });
          await page.getByRole('button', { name: `Actions for ${collisionName}`, exact: true }).click({ timeout: UI_READY });
          await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
          await expect(parentR4.getByRole('checkbox', { name: 'Active', exact: true })).not.toBeChecked({ timeout: UI_READY });
          await expect(parentR4.getByRole('textbox', { name: 'Name', exact: true })).toHaveValue(collisionName, { timeout: UI_READY });
          await expect(parentR4.getByRole('textbox', { name: 'Description', exact: true })).toHaveValue(collisionStored.description, { timeout: UI_READY });
          await expect(parentR4.getByText(new RegExp(`^${collisionKey.name} \\(`))).toBeVisible({ timeout: UI_READY });
        }, { timeout: UI_READY });
        await test.step('both pass-through route notes read as written, in light and dark', async () => {
          const notes = {
            'note-redaction': parentR4.getByText('Pass-through routes such as /v1/responses and /v1/completions get the redaction or are refused.', { exact: true }),
            'note-block-refuses': parentR4.getByText('On the routes for images, rerank, transcription, translation, files and batches, a check set to Block in an Enforce policy refuses every request, even one without a match.', { exact: true }),
          };
          // The app's theme setting is "system", so the browser's colour scheme picks the theme.
          for (const theme of ['light', 'dark'] as const) {
            await page.emulateMedia({ colorScheme: theme });
            await expect(page.locator('body')).toHaveAttribute('data-theme', theme, { timeout: UI_READY });
            for (const [name, note] of Object.entries(notes)) {
              await note.scrollIntoViewIfNeeded({ timeout: UI_READY });
              await expect(note).toBeVisible({ timeout: UI_READY });
              await testInfo.attach(`${name}-${theme}`, { body: await note.screenshot({ animations: 'disabled' }), contentType: 'image/png' });
            }
          }
          await page.emulateMedia({ colorScheme: 'light' });
          await expect(page.locator('body')).toHaveAttribute('data-theme', 'light', { timeout: UI_READY });
        }, { timeout: 2 * UI_READY });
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
    await Promise.allSettled([
      testInfo.attach('request-ids', { body: JSON.stringify({ cacheNamespace, requests: requestIds }), contentType: 'application/json' }),
      gateway.dispose(),
      context.close(),
      accounts.dispose(),
    ]);
  }
});
