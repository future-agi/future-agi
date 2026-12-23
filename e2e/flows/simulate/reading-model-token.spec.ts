import { createHash, randomBytes } from 'node:crypto';
import type { APIRequestContext } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { uploadAgentSource } from '../../lib/agent-source';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { knowledgeHeaders } from '../../lib/kb-upload';
import { provisionActor, type TestActor } from '../../lib/provisioning';
import { POLL } from '../../lib/state-probe';

test.skip(process.env.E2E_STACK === 'standalone', 'agent reading runs on worker-reading and mock-daytona in the distributed E2E stack');

// futureagi/simulate/urls.py agents-scan and agents-scan-detail.
const SCAN_PATH = '/simulate/agents/scan/';
// futureagi/simulate/urls.py agent-reading-model-messages (reading_model_credentials.ENDPOINT_PATH).
const MODEL_MESSAGES_PATH = '/simulate/api/agent-reading-model/v1/messages';
// futureagi/simulate/services/reading_model_credentials.py TOKEN_PREFIX.
const RUN_TOKEN_PREFIX = 'fagi_ep_rd_';
// e2e/stack/mock-daytona/server.mjs: the prompt of the reading session's model call, and its
// loopback routes for that call and for the same call again.
const MODEL_PROBE = 'e2e reading sandbox model probe';
const MODEL_CALLS = `${E2E.daytonaMockUrl}/model-calls`;
const MODEL_REPLAY = `${E2E.daytonaMockUrl}/model-calls/replay`;
// e2e/stack/docker-compose.e2e.yml worker-reading ALK_HARNESS_MODEL: the e2e gateway serves it from
// mock-llm, whose answer echoes the last user message; the gateway returns it as a Messages reply.
const ECHO = `echo: ${MODEL_PROBE}`;

interface ModelCall {
  sandboxId: string;
  labels: Record<string, string>;
  keyKind: string;
  status: number | null;
  reply: string;
  error?: string;
}

test(
  'SIM-E2E-106: an agent scan reaches its model only on its own run token, which stops working when the scan ends',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-106',
      area: 'simulate',
      userGoal:
        'A developer scans an uploaded agent folder; the scan sandbox reaches its model through the platform on a token of its own, never a platform key, and that token stops working once the scan ends',
      steps: [
        'upload the agent folder through the sources API',
        'start a scan of the upload and wait for it to find the agent',
        'read the reading sandbox model call the mock sandbox made on the material it was handed',
        'repeat that call after the scan ended',
        'call the model endpoint with a made-up run token, the developer session token and no token',
      ],
      backendChecks: [
        'the scan reached found in PG simulate_agent_scan, scoped to the actor org',
        'the scan sandbox was handed a run token (not a platform key) and its Messages call on it returned 200 with the mock model echo',
        'the same call after the scan ended is refused 401 authentication_invalid (the token was revoked)',
        'a made-up run token and the developer session token are refused 401 authentication_invalid, and no token 401 authentication_required',
      ],
    }),
  },
  async ({ request, actor, probe }, testInfo) => {
    test.setTimeout(POLL.ASYNC_JOB.timeout * 2 + 60_000);
    const headers = knowledgeHeaders(actor);

    let scanId = '';
    await test.step('upload the agent folder and start a scan', async () => {
      const tag = `e2e-reading-106-${testInfo.workerIndex}-${Date.now().toString(36)}`;
      const source = await uploadAgentSource(request, actor, undefined, { contentTag: tag });
      const response = await request.post(`${E2E.apiUrl}${SCAN_PATH}`, {
        headers, data: { kind: 'archive', archive_artifact_id: source.source_id },
      });
      expect(response.status(), await response.text()).toBe(202);
      const startedBody = (await response.json()) as { id: string; status: string };
      expect(startedBody.status).toBe('pending');
      scanId = startedBody.id;
      await testInfo.attach('seeded-scan', { contentType: 'application/json',
        body: JSON.stringify({ sourceId: source.source_id, scanId, organizationId: actor.organizationId }) });
    });

    await test.step('the scan finds the agent', async () => {
      await expect.poll(async () => {
        const response = await request.get(`${E2E.apiUrl}${SCAN_PATH}${scanId}/`, { headers });
        return response.ok() ? (await response.json()).status : `http ${response.status()}`;
      }, POLL.ASYNC_JOB).toBe('found');
      const rows = await probe.pg<{ status: string }>(
        'SELECT status FROM simulate_agent_scan WHERE organization_id = $1 AND id = $2',
        [actor.organizationId, scanId]);
      expect(rows.map((r) => r.status)).toEqual(['found']);
    }, { timeout: POLL.ASYNC_JOB.timeout + 15_000 });

    let call: ModelCall | undefined;
    await test.step('the scan sandbox reached its model on a run token', async () => {
      const response = await request.get(MODEL_CALLS);
      expect(response.status()).toBe(200);
      const calls = ((await response.json()).modelCalls as ModelCall[])
        .filter((one) => one.labels['futureagi.agent_scan'] === scanId);
      await testInfo.attach('model-calls', { contentType: 'application/json', body: JSON.stringify(calls) });
      expect(calls).toHaveLength(1);
      call = calls[0];
      expect(call.keyKind).toBe('run-token');
      expect(call.status, call.reply || call.error).toBe(200);
      expect(JSON.parse(call.reply).content).toEqual([{ type: 'text', text: ECHO }]);
    });

    await test.step('the run token stops working once the scan ended', async () => {
      const response = await request.post(MODEL_REPLAY, { data: { sandboxId: call?.sandboxId } });
      expect(response.status()).toBe(200);
      const replay = (await response.json()) as ModelCall;
      await testInfo.attach('replay', { contentType: 'application/json', body: JSON.stringify(replay) });
      expect(replay.status, replay.reply).toBe(401);
      expect(JSON.parse(replay.reply).error).toBe('authentication_invalid');
    });

    await test.step('only a live run token is accepted', async () => {
      const body = { model: 'claude-fixture', max_tokens: 16, messages: [{ role: 'user', content: MODEL_PROBE }] };
      const refusals: Record<string, string | undefined> = {
        // Built here, never a stored literal: the prefix of a run token and random bytes.
        'made-up run token': `${RUN_TOKEN_PREFIX}${randomBytes(32).toString('base64url')}`,
        'developer session token': actor.tokens.access,
        'no token': undefined,
      };
      const seen: Record<string, [number, string]> = {};
      for (const [name, token] of Object.entries(refusals)) {
        const response = await request.post(`${E2E.apiUrl}${MODEL_MESSAGES_PATH}`, {
          headers: token ? { Authorization: `Bearer ${token}` } : {}, data: body,
        });
        const text = await response.text();
        let code = text;
        try { code = JSON.parse(text).error; } catch { /* not JSON: the raw text shows below */ }
        seen[name] = [response.status(), code];
      }
      expect(seen).toEqual({
        'made-up run token': [401, 'authentication_invalid'],
        'developer session token': [401, 'authentication_invalid'],
        'no token': [401, 'authentication_required'],
      });
    });
  },
);

// E2E-image-only reading route override and structured route-log capture (e2e/stack/backend/e2e_reading_route.py).
const READING_ROUTE_OVERRIDE_PATH = '/simulate/e2e/reading-route/';
const READING_ROUTE_LOGS_PATH = '/simulate/e2e/reading-route/logs/';
// agentcc/urls.py: org provider credentials and cost-tracking config for isolated platform orgs.
const PROVIDER_CREDENTIALS_PATH = '/agentcc/provider-credentials/';
const ORG_CONFIGS_PATH = '/agentcc/org-configs/';
// e2e/stack/mock-daytona/server.mjs loopback control routes.
const READING_INSPECTIONS = `${E2E.daytonaMockUrl}/reading-inspections`;
const MODEL_REPLAY_DIRECT = `${E2E.daytonaMockUrl}/model-calls/replay-direct`;
const READING_ROUTE_HOLD = `${E2E.daytonaMockUrl}/reading-route/hold`;
const READING_ROUTE_RELEASE = `${E2E.daytonaMockUrl}/reading-route/release`;
const DIRECT_URL_ENV = 'ALK_READING_DIRECT_GATEWAY_URL';
const DIRECT_KEY_ENV = 'ALK_READING_DIRECT_GATEWAY_API_KEY';
const FOUR_COMMAND_NAMES = [
  'AGENTCC_API_KEY',
  'AGENTCC_BASE_URL',
  'ALK_CLAUDE_GATEWAY_API_KEY',
  'ALK_CLAUDE_GATEWAY_URL',
] as const;
const READING_MODEL = 'gpt-4o';
const DISALLOWED_MODEL = 'gpt-4o-mini';

interface RouteSessionMetadata {
  ready?: boolean;
  routeActive?: boolean;
  usingBackend?: boolean;
  directEnvAbsent?: boolean;
  envUrlsMatch?: boolean;
  envKeysMatch?: boolean;
  commandHasFourNames?: boolean;
  commandHasDirectNames?: boolean;
  error?: string;
}

interface ReadingInspection {
  sandboxId: string;
  labels: Record<string, string>;
  jobName: string | null;
  secretsKeys: string[];
  commandExportNames: string[];
  commandContainsDirectNames: boolean;
  commandContainsDirectKeyValue: boolean;
  keyKind: string;
  directKeyKind: string;
  runTokenHash: string | null;
  directKeyHash: string | null;
  uploadedValueHashes: string[];
  directLiveCall: { status: number | null; reply: string; error?: string } | null;
  held: boolean;
  holdTimedOut: boolean;
  routeSession: RouteSessionMetadata | null;
}

interface RouteLogsPayload {
  launchLogs: Array<{
    event: string;
    route: string;
    reason: string;
    sandbox_id: string;
    run_id: string;
    reading: string;
  }>;
  backendRouteLogs: Array<{
    event: string;
    detail: string;
    label: string;
    organization_id: string;
    model: string;
    endpoint: string;
  }>;
  backendModelCalls: Array<{
    label: string;
    organization_id: string;
    endpoint: string;
    status: number;
    error: string;
  }>;
}

interface RouteCallResult {
  status: number | null;
  contentType: string;
  hasGatewayRequestId: boolean;
  body: string;
  elapsedMs: number;
  requestBytes?: number;
  gatewayConnectsDelta?: number;
  backendConnectsDelta?: number;
  error: string | null;
}

interface RouteCallsResponse {
  sandboxId: string;
  results: RouteCallResult[];
  usingBackend: boolean;
  directEnvAbsent: boolean;
  gatewayConnectsDelta: number;
  backendConnectsDelta: number;
  connectCounts: { gateway: number; backend: number };
}

interface RouteStatusResponse {
  sandboxId: string;
  routeActive: boolean;
  usingBackend: boolean;
  directEnvAbsent: boolean;
  connectCounts: { gateway: number; backend: number };
}

interface GatewayKeyEntry {
  id: string;
  metadata?: Record<string, string>;
}

const sha256 = (value: string) => createHash('sha256').update(value).digest('hex');

async function setupPlatformOrg(
  req: APIRequestContext,
  label: string,
  customPricing?: Record<string, { input_per_mtok: number; output_per_mtok: number }>,
): Promise<TestActor> {
  const platformActor = await provisionActor(req, label);
  await platformActor.api.post(PROVIDER_CREDENTIALS_PATH, {
    provider_name: 'openai',
    credentials: { api_key: 'synthetic-local-only' },
    api_format: 'openai',
    models_list: [READING_MODEL, DISALLOWED_MODEL],
  });
  await platformActor.api.post(ORG_CONFIGS_PATH, {
    cost_tracking: {
      enabled: true,
      ...(customPricing ? { custom_pricing: customPricing } : {}),
    },
    change_description: `e2e-${label}`,
  });
  await expect.poll(async () => {
    const res = await req.get(`${E2E.gatewayUrl}/-/orgs/configs`, {
      headers: { Authorization: `Bearer ${E2E.gatewayAdminToken}` },
    });
    if (!res.ok()) return null;
    const body = (await res.json()) as {
      data: Record<string, {
        providers?: Record<string, { models?: string[] }>;
        cost_tracking?: {
          enabled?: boolean;
          custom_pricing?: Record<string, { input_per_mtok: number; output_per_mtok: number }>;
        };
      }>;
    };
    const org = body.data[platformActor.organizationId];
    return {
      models: [...(org?.providers?.openai?.models ?? [])].sort(),
      enabled: Boolean(org?.cost_tracking?.enabled),
      pricing: customPricing ? org?.cost_tracking?.custom_pricing?.[READING_MODEL] ?? null : null,
    };
  }, POLL.ASYNC_JOB).toEqual({
    models: [DISALLOWED_MODEL, READING_MODEL].sort(),
    enabled: true,
    pricing: customPricing ? customPricing[READING_MODEL] : null,
  });
  return platformActor;
}

function messagesBody(model: string, prompt: string) {
  return {
    model,
    max_tokens: 16,
    messages: [{ role: 'user', content: prompt }],
  };
}

test(
  'SIM-E2E-126: a reading launch passes its temporary gateway key only in the secrets file and revokes both credentials on exit',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-126',
      area: 'simulate',
      userGoal:
        "A reading's launch makes a temporary gateway key and passes it in the secrets file; with no key it runs on the backend route without placing the shared platform key in the inspected upload files or command exports, and when the reading ends both the temporary key and the run token stop working",
      steps: [
        'provision an isolated platform organization with mock OpenAI routing on the gateway and bind the reading organization to it',
        'upload an agent folder and run a reading scan with a temporary gateway key, then inspect the uploaded secrets file and recorded command on mock-daytona',
        'replay both the temporary gateway key against the gateway and the run token against the backend after the scan ends',
        'disable temporary key minting for the reading organization, run a second scan, and verify it runs on the backend route without the shared platform key in simulator-secrets.json, secrets.json, /work/job.json, the command-id file, or command exports',
      ],
      backendChecks: [
        'the two direct gateway names appear in the uploaded simulator-secrets.json and not in the recorded Daytona command',
        'the temporary gateway key answers 200 on the gateway while the reading is live and 401 invalid_api_key after the scan ends',
        'the run token answers 200 while live and 401 authentication_invalid after the scan ends',
        'with no temporary key, the reading logs route=backend, completes 200 on the backend model route with a run token, emits no used-the-backend-route log, and omits the shared platform key from simulator-secrets.json, secrets.json, /work/job.json, the command-id file, and command exports',
      ],
    }),
  },
  async ({ request, actor, probe }, testInfo) => {
    test.setTimeout(POLL.ASYNC_JOB.timeout * 4 + 120_000);
    const headers = knowledgeHeaders(actor);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    expect(E2E.gatewayInternalKey.length).toBeGreaterThan(0);
    const sharedKeyHash = sha256(E2E.gatewayInternalKey);
    const platformActor = await setupPlatformOrg(request, `reading-d-${suffix}`);
    await testInfo.attach('reading-d-orgs', {
      contentType: 'application/json',
      body: JSON.stringify({
        customerOrgId: actor.organizationId,
        platformOrgId: platformActor.organizationId,
      }),
    });

    try {
      let directScanId = '';
      let directInspection: ReadingInspection | undefined;
      await test.step('run a reading with a temporary gateway key', async () => {
        await actor.api.post(READING_ROUTE_OVERRIDE_PATH, {
          platform_org_id: platformActor.organizationId,
          disable_direct_key: false,
        });
        const directName = `e2e-reading-d-direct-${suffix}`;
        const source = await uploadAgentSource(request, actor, directName, { contentTag: directName });
        const started = await request.post(`${E2E.apiUrl}${SCAN_PATH}`, {
          headers,
          data: { kind: 'archive', archive_artifact_id: source.source_id },
        });
        expect(started.status(), await started.text()).toBe(202);
        const startedBody = (await started.json()) as { id: string; status: string };
        expect(startedBody.status).toBe('pending');
        directScanId = startedBody.id;
        await testInfo.attach('seeded-direct-scan', {
          contentType: 'application/json',
          body: JSON.stringify({ scanId: directScanId, sourceId: source.source_id }),
        });
        await expect.poll(async () => {
          const response = await request.get(`${E2E.apiUrl}${SCAN_PATH}${directScanId}/`, { headers });
          return response.ok() ? (await response.json()).status : `http ${response.status()}`;
        }, POLL.ASYNC_JOB).toBe('found');
        const rows = await probe.pg<{ status: string }>(
          'SELECT status FROM simulate_agent_scan WHERE organization_id = $1 AND id = $2',
          [actor.organizationId, directScanId],
        );
        expect(rows.map((r) => r.status)).toEqual(['found']);
      });

      await test.step('the two direct names are in the secrets file and not in the recorded command', async () => {
        const res = await request.get(READING_INSPECTIONS);
        expect(res.status()).toBe(200);
        const matches = ((await res.json()).inspections as ReadingInspection[])
          .filter((one) => one.labels['futureagi.agent_scan'] === directScanId);
        expect(matches).toHaveLength(1);
        directInspection = matches[0];
        await testInfo.attach('direct-inspection', {
          contentType: 'application/json',
          body: JSON.stringify({
            scanId: directScanId,
            sandboxId: directInspection.sandboxId,
            secretsKeys: directInspection.secretsKeys,
            commandExportNames: directInspection.commandExportNames,
            commandContainsDirectNames: directInspection.commandContainsDirectNames,
            commandContainsDirectKeyValue: directInspection.commandContainsDirectKeyValue,
            keyKind: directInspection.keyKind,
            directKeyKind: directInspection.directKeyKind,
            directLiveStatus: directInspection.directLiveCall?.status ?? null,
          }),
        });
        expect(directInspection.secretsKeys).toContain(DIRECT_URL_ENV);
        expect(directInspection.secretsKeys).toContain(DIRECT_KEY_ENV);
        for (const name of FOUR_COMMAND_NAMES) {
          expect(directInspection.commandExportNames).toContain(name);
        }
        expect(directInspection.commandExportNames).not.toContain(DIRECT_URL_ENV);
        expect(directInspection.commandExportNames).not.toContain(DIRECT_KEY_ENV);
        expect(directInspection.commandContainsDirectNames).toBe(false);
        expect(directInspection.commandContainsDirectKeyValue).toBe(false);
        expect(directInspection.keyKind).toBe('run-token');
        expect(directInspection.directKeyKind).toBe('gateway-key');
        expect(directInspection.runTokenHash).toBeTruthy();
        expect(directInspection.directKeyHash).toBeTruthy();
        expect(directInspection.uploadedValueHashes).toContain(directInspection.runTokenHash);
        expect(directInspection.uploadedValueHashes).toContain(directInspection.directKeyHash);
        expect(directInspection.uploadedValueHashes).not.toContain(sharedKeyHash);
        expect(directInspection.directLiveCall?.status, directInspection.directLiveCall?.reply).toBe(200);
        expect(JSON.parse(directInspection.directLiveCall?.reply || '{}').content)
          .toEqual([{ type: 'text', text: ECHO }]);

        const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
          sandbox_id: directInspection.sandboxId,
          scan_id: directScanId,
        });
        expect(logs.launchLogs.map((l) => l.route)).toEqual(['direct']);
      });

      await test.step('when the reading ends, both the temporary gateway key and the run token stop working', async () => {
        const directReplayRes = await request.post(MODEL_REPLAY_DIRECT, {
          data: { sandboxId: directInspection?.sandboxId },
        });
        expect(directReplayRes.status()).toBe(200);
        const directReplay = (await directReplayRes.json()) as { status: number | null; reply: string };
        expect(directReplay.status, directReplay.reply).toBe(401);
        expect(JSON.parse(directReplay.reply).error?.code).toBe('invalid_api_key');

        const tokenReplayRes = await request.post(MODEL_REPLAY, {
          data: { sandboxId: directInspection?.sandboxId },
        });
        expect(tokenReplayRes.status()).toBe(200);
        const tokenReplay = (await tokenReplayRes.json()) as { status: number | null; reply: string };
        expect(tokenReplay.status, tokenReplay.reply).toBe(401);
        expect(JSON.parse(tokenReplay.reply).error).toBe('authentication_invalid');
      });

      await test.step('with no temporary key, the reading runs on the backend route without the shared key in secrets.json, simulator-secrets.json, /work/job.json, command-id, or exports', async () => {
        await actor.api.post(READING_ROUTE_OVERRIDE_PATH, { disable_direct_key: true });
        const noKeyName = `e2e-reading-d-nokey-${suffix}`;
        const source = await uploadAgentSource(request, actor, noKeyName, { contentTag: noKeyName });
        const started = await request.post(`${E2E.apiUrl}${SCAN_PATH}`, {
          headers,
          data: { kind: 'archive', archive_artifact_id: source.source_id },
        });
        expect(started.status(), await started.text()).toBe(202);
        const startedBody = (await started.json()) as { id: string; status: string };
        expect(startedBody.status).toBe('pending');
        const noKeyScanId = startedBody.id;
        await testInfo.attach('seeded-nokey-scan', {
          contentType: 'application/json',
          body: JSON.stringify({ scanId: noKeyScanId, sourceId: source.source_id }),
        });
        await expect.poll(async () => {
          const response = await request.get(`${E2E.apiUrl}${SCAN_PATH}${noKeyScanId}/`, { headers });
          return response.ok() ? (await response.json()).status : `http ${response.status()}`;
        }, POLL.ASYNC_JOB).toBe('found');
        const rows = await probe.pg<{ status: string }>(
          'SELECT status FROM simulate_agent_scan WHERE organization_id = $1 AND id = $2',
          [actor.organizationId, noKeyScanId],
        );
        expect(rows.map((r) => r.status)).toEqual(['found']);

        const inspRes = await request.get(READING_INSPECTIONS);
        expect(inspRes.status()).toBe(200);
        const matches = ((await inspRes.json()).inspections as ReadingInspection[])
          .filter((one) => one.labels['futureagi.agent_scan'] === noKeyScanId);
        expect(matches).toHaveLength(1);
        const noKeyInspection = matches[0];
        await testInfo.attach('nokey-inspection', {
          contentType: 'application/json',
          body: JSON.stringify({ scanId: noKeyScanId, sandboxId: noKeyInspection.sandboxId }),
        });
        expect(noKeyInspection.secretsKeys).not.toContain(DIRECT_URL_ENV);
        expect(noKeyInspection.secretsKeys).not.toContain(DIRECT_KEY_ENV);
        expect(noKeyInspection.commandContainsDirectNames).toBe(false);
        expect(noKeyInspection.keyKind).toBe('run-token');
        expect(noKeyInspection.directKeyKind).toBe('none');
        expect(noKeyInspection.runTokenHash).toBeTruthy();
        expect(noKeyInspection.directKeyHash).toBeNull();
        expect(noKeyInspection.uploadedValueHashes).toContain(noKeyInspection.runTokenHash);
        expect(noKeyInspection.uploadedValueHashes).not.toContain(sharedKeyHash);

        const callsRes = await request.get(MODEL_CALLS);
        expect(callsRes.status()).toBe(200);
        const calls = ((await callsRes.json()).modelCalls as ModelCall[])
          .filter((one) => one.labels['futureagi.agent_scan'] === noKeyScanId);
        expect(calls).toHaveLength(1);
        expect(calls[0].keyKind).toBe('run-token');
        expect(calls[0].status, calls[0].reply || calls[0].error).toBe(200);
        expect(JSON.parse(calls[0].reply).content).toEqual([{ type: 'text', text: ECHO }]);

        const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
          sandbox_id: noKeyInspection.sandboxId,
          scan_id: noKeyScanId,
        });
        expect(logs.launchLogs.map((l) => l.route)).toEqual(['backend']);
        expect(logs.backendRouteLogs).toEqual([]);

        const replayRes = await request.post(MODEL_REPLAY, {
          data: { sandboxId: noKeyInspection.sandboxId },
        });
        expect(replayRes.status()).toBe(200);
        const replay = (await replayRes.json()) as { status: number | null; reply: string };
        expect(replay.status, replay.reply).toBe(401);
        expect(JSON.parse(replay.reply).error).toBe('authentication_invalid');
      });
    } finally {
      await actor.api.post(READING_ROUTE_OVERRIDE_PATH, { reset: true }).catch(() => {});
    }
  },
);

test(
  'SIM-E2E-127: a reading calls the gateway directly and moves to the backend route if its key is refused',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-127',
      area: 'simulate',
      userGoal:
        'A reading calls the gateway directly and moves to the backend route if its key is refused, while keeping model restrictions, spend caps, and one-shot route logging intact against the real gateway and backend',
      steps: [
        'provision isolated platform organizations on the gateway (normal pricing and high per-token pricing to reach the key grant cap deterministically)',
        'case 1 (good key): verify calls reach the gateway directly and none reaches the backend model route',
        'case 2 (key revoked partway): revoke the temporary key mid-reading, verify 401 invalid_api_key, verify a multi-MB next call moves to the backend cleanly, and verify later calls never reach the gateway again',
        'case 3 (unreachable gateway address): swap the direct gateway address in reading-route to a closed port and to a stalled handshake listener without touching the shared gateway, verify both move to the backend within their connect bounds and later calls stay there',
        'case 4 (disallowed model): send a model outside the key allowlist, verify gateway model_not_permitted and backend reading_model_not_allowed, and verify later allowed calls still go directly to the gateway',
        'case 5 (cap reached): exhaust the real grant cap on the high-priced platform org, verify the cap message comes back without moving to the backend',
        'case 6 (concurrent move): revoke the key and send five concurrent calls, verify the burst hits the gateway first, all succeed, a follow-up call skips the gateway, and exactly one backend route log line says used the backend route beside a direct launch log',
      ],
      backendChecks: [
        'case 1 records two 200 rows in PG agentcc_request_log for the temporary key and zero backend model calls',
        'case 2 moves on 401 invalid_api_key with a 5 MiB body, serves later calls from backend with zero gateway socket connects, and logs used the backend route once',
        'case 3 fails over to backend on both immediate connection refusal and bounded stalled connect timeout while the shared gateway remains healthy and answering 200 on the real key',
        'case 4 returns 403 model_not_permitted from gateway and 403 reading_model_not_allowed from backend while keeping later gpt-4o calls direct to gateway with zero used-the-backend-route logs',
        'case 5 returns 402 agent_key_budget_exhausted without cannot be read and records zero backend model calls',
        'case 6 records launch route=direct, at least two gateway connects during the burst, zero gateway connects on the post-burst call, six 200 backend calls, and exactly one reading_model_used_backend_route log line worded used the backend route',
      ],
    }),
  },
  async ({ request, actor, probe }, testInfo) => {
    test.setTimeout(POLL.ASYNC_JOB.timeout * 7 + 180_000);
    const headers = knowledgeHeaders(actor);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const platformActor = await setupPlatformOrg(request, `reading-c-norm-${suffix}`);
    // mock-llm returns 7 prompt + 7 completion tokens = 14 tokens; at $500,000/MTok,
    // one call costs $7.00 and exhausts the real $5.00 reading grant cap cleanly.
    const capPlatformActor = await setupPlatformOrg(request, `reading-c-cap-${suffix}`, {
      [READING_MODEL]: { input_per_mtok: 500_000, output_per_mtok: 500_000 },
    });
    await testInfo.attach('reading-route-orgs', {
      contentType: 'application/json',
      body: JSON.stringify({
        customerOrgId: actor.organizationId,
        platformOrgId: platformActor.organizationId,
        capPlatformOrgId: capPlatformActor.organizationId,
      }),
    });

    const waitForGatewayKeyId = async (runId: string): Promise<string> => {
      let foundId = '';
      await expect.poll(async () => {
        const res = await request.get(`${E2E.gatewayUrl}/-/keys`, {
          headers: { Authorization: `Bearer ${E2E.gatewayAdminToken}` },
        });
        if (!res.ok()) return '';
        const list = ((await res.json()).data ?? []) as GatewayKeyEntry[];
        const match = list.find((k) => k.metadata?.run_id === runId);
        foundId = match?.id ?? '';
        return foundId;
      }, POLL.ASYNC_JOB).not.toBe('');
      return foundId;
    };

    const routeStatus = async (sandboxId: string): Promise<RouteStatusResponse> => {
      const res = await request.get(`${E2E.readingRouteUrl}/sessions/${encodeURIComponent(sandboxId)}`);
      expect(res.status(), await res.text()).toBe(200);
      return (await res.json()) as RouteStatusResponse;
    };

    const routeCalls = async (
      sandboxId: string,
      requests: Array<{
        path?: string;
        target?: 'route' | 'backend' | 'gateway';
        body: Record<string, unknown>;
        padBytes?: number;
      }>,
      concurrent = false,
      timeoutSeconds?: number,
    ): Promise<RouteCallsResponse> => {
      const res = await request.post(`${E2E.readingRouteUrl}/sessions/${encodeURIComponent(sandboxId)}/calls`, {
        data: { requests, concurrent, ...(timeoutSeconds !== undefined ? { timeoutSeconds } : {}) },
      });
      expect(res.status(), await res.text()).toBe(200);
      return (await res.json()) as RouteCallsResponse;
    };

    const withHeldReading = async (
      caseName: string,
      opts: {
        platformOrgId: string;
        swapDeadDirectGateway?: boolean;
        swapStalledDirectGateway?: boolean;
        connectTimeoutSeconds?: number;
      },
      run: (ctx: { scanId: string; sandboxId: string; keyId: string; runId: string }) => Promise<void>,
    ) => {
      const jobName = `e2e-reading-c-${caseName}-${suffix}`;
      await actor.api.post(READING_ROUTE_OVERRIDE_PATH, {
        platform_org_id: opts.platformOrgId,
        disable_direct_key: false,
      });
      const source = await uploadAgentSource(request, actor, jobName, { contentTag: jobName });
      const armed = await request.post(READING_ROUTE_HOLD, {
        data: {
          name: jobName,
          swapDeadDirectGateway: Boolean(opts.swapDeadDirectGateway),
          swapStalledDirectGateway: Boolean(opts.swapStalledDirectGateway),
          ...(opts.connectTimeoutSeconds !== undefined
            ? { connectTimeoutSeconds: opts.connectTimeoutSeconds }
            : {}),
        },
      });
      expect(armed.status(), await armed.text()).toBe(200);
      const started = await request.post(`${E2E.apiUrl}${SCAN_PATH}`, {
        headers,
        data: { kind: 'archive', archive_artifact_id: source.source_id },
      });
      expect(started.status(), await started.text()).toBe(202);
      const startedBody = (await started.json()) as { id: string; status: string };
      expect(startedBody.status).toBe('pending');
      const scanId = startedBody.id;
      await testInfo.attach(`seeded-scan-${caseName}`, {
        contentType: 'application/json',
        body: JSON.stringify({ scanId, sourceId: source.source_id, platformOrgId: opts.platformOrgId }),
      });
      let inspection: ReadingInspection | undefined;
      let bodyFailed = false;
      try {
        await expect.poll(async () => {
          const res = await request.get(READING_INSPECTIONS);
          if (!res.ok()) return 'pending';
          inspection = ((await res.json()).inspections as ReadingInspection[])
            .find((one) => one.labels['futureagi.agent_scan'] === scanId);
          if (inspection?.routeSession?.error) {
            return `error: ${inspection.routeSession.error}`;
          }
          return inspection?.held && inspection.routeSession?.ready ? 'ready' : 'pending';
        }, POLL.ASYNC_JOB).not.toBe('pending');
        expect(inspection?.routeSession?.error, JSON.stringify(inspection?.routeSession)).toBeFalsy();
        expect(inspection?.held && inspection.routeSession?.ready, JSON.stringify(inspection)).toBe(true);
        const live = inspection!;
        expect(live.routeSession?.routeActive, JSON.stringify(live.routeSession)).toBe(true);
        expect(live.routeSession?.directEnvAbsent).toBe(true);
        expect(live.routeSession?.envUrlsMatch).toBe(true);
        expect(live.routeSession?.envKeysMatch).toBe(true);
        expect(live.routeSession?.commandHasFourNames).toBe(true);
        expect(live.routeSession?.commandHasDirectNames).toBe(false);

        let runId = '';
        await expect.poll(async () => {
          const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
            sandbox_id: live.sandboxId,
            scan_id: scanId,
          });
          const directLaunch = logs.launchLogs.find((l) => l.route === 'direct');
          runId = directLaunch?.run_id ?? '';
          return runId;
        }, POLL.ASYNC_JOB).not.toBe('');
        const keyId = await waitForGatewayKeyId(runId);
        await testInfo.attach(`seeded-session-${caseName}`, {
          contentType: 'application/json',
          body: JSON.stringify({ scanId, sandboxId: live.sandboxId, keyId, runId }),
        });
        await run({ scanId, sandboxId: live.sandboxId, keyId, runId });
      } catch (err) {
        bodyFailed = true;
        throw err;
      } finally {
        if (inspection?.sandboxId) {
          if (bodyFailed) {
            await request.post(READING_ROUTE_RELEASE, {
              data: { sandboxId: inspection.sandboxId },
            }).catch(() => {});
          } else {
            const rel = await request.post(READING_ROUTE_RELEASE, {
              data: { sandboxId: inspection.sandboxId },
            });
            expect(rel.status(), await rel.text()).toBe(200);
            const relBody = (await rel.json()) as { released: boolean; holdTimedOut?: boolean };
            expect(relBody.released, JSON.stringify(relBody)).toBe(true);
            expect(relBody.holdTimedOut ?? false, JSON.stringify(relBody)).toBe(false);
          }
        }
        if (!bodyFailed) {
          await expect.poll(async () => {
            const response = await request.get(`${E2E.apiUrl}${SCAN_PATH}${scanId}/`, { headers });
            return response.ok() ? (await response.json()).status : `http ${response.status()}`;
          }, POLL.ASYNC_JOB).toBe('found');
        }
      }
    };

    try {
      await test.step('case 1: a good key reaches the gateway directly and never hits the backend model route', async () => {
        await withHeldReading('good', { platformOrgId: platformActor.organizationId }, async ({ scanId, sandboxId, keyId }) => {
          const p1 = `c1-call-1-${suffix}`;
          const p2 = `c1-call-2-${suffix}`;
          const out = await routeCalls(sandboxId, [
            { body: messagesBody(READING_MODEL, p1) },
            { body: messagesBody(READING_MODEL, p2) },
          ]);
          expect(out.usingBackend).toBe(false);
          expect(out.directEnvAbsent).toBe(true);
          expect(out.results.map((r) => r.status)).toEqual([200, 200]);
          expect(JSON.parse(out.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p1}` }]);
          expect(JSON.parse(out.results[1].body).content).toEqual([{ type: 'text', text: `echo: ${p2}` }]);
          for (const r of out.results) {
            expect(r.hasGatewayRequestId).toBe(true);
            expect(r.gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
            expect(r.backendConnectsDelta).toBe(0);
          }

          await expect.poll(async () => {
            const rows = await probe.pg<{ status_code: number; model: string }>(
              `SELECT status_code, model FROM agentcc_request_log
               WHERE organization_id = $1 AND api_key_id = $2 AND deleted = false`,
              [platformActor.organizationId, keyId],
            );
            return rows.map((r) => [r.status_code, r.model]);
          }, POLL.ASYNC_JOB).toEqual([
            [200, READING_MODEL],
            [200, READING_MODEL],
          ]);

          const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
            sandbox_id: sandboxId,
            scan_id: scanId,
          });
          expect(logs.backendModelCalls).toEqual([]);
          expect(logs.backendRouteLogs).toEqual([]);
        });
      });

      await test.step('case 2: a key revoked partway moves to the backend and sends no later call to the gateway', async () => {
        await withHeldReading('revoked', { platformOrgId: platformActor.organizationId }, async ({ scanId, sandboxId, keyId }) => {
          const p1 = `c2-before-revoke-${suffix}`;
          const first = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, p1) }]);
          expect(first.usingBackend).toBe(false);
          expect(first.results[0].status).toBe(200);
          expect(first.results[0].hasGatewayRequestId).toBe(true);
          expect(first.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
          expect(first.results[0].backendConnectsDelta).toBe(0);

          const revoked = await request.delete(`${E2E.gatewayUrl}/-/keys/${encodeURIComponent(keyId)}`, {
            headers: { Authorization: `Bearer ${E2E.gatewayAdminToken}` },
          });
          expect(revoked.status(), await revoked.text()).toBe(200);

          const directProbeRes = await request.post(MODEL_REPLAY_DIRECT, { data: { sandboxId } });
          expect(directProbeRes.status()).toBe(200);
          const directProbe = (await directProbeRes.json()) as { status: number | null; reply: string };
          expect(directProbe.status, directProbe.reply).toBe(401);
          expect(JSON.parse(directProbe.reply).error?.code).toBe('invalid_api_key');

          const p2 = `c2-after-revoke-1-${suffix}`;
          // Send a 5 MiB body so the gateway returns early 401 before draining the body.
          const second = await routeCalls(sandboxId, [
            { body: messagesBody(READING_MODEL, p2), padBytes: 5_242_880 },
          ]);
          expect(second.usingBackend).toBe(true);
          expect(second.results[0].requestBytes).toBeGreaterThanOrEqual(5_242_880);
          expect(second.results[0].status, second.results[0].error || second.results[0].body).toBe(200);
          expect(second.results[0].hasGatewayRequestId).toBe(false);
          expect(JSON.parse(second.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p2}` }]);
          expect(second.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(2);
          expect(second.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

          const p3 = `c2-after-revoke-2-${suffix}`;
          const third = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, p3) }]);
          expect(third.usingBackend).toBe(true);
          expect(third.results[0].status).toBe(200);
          expect(third.results[0].hasGatewayRequestId).toBe(false);
          expect(JSON.parse(third.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p3}` }]);
          expect(third.results[0].gatewayConnectsDelta).toBe(0);
          expect(third.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

          const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
            sandbox_id: sandboxId,
            scan_id: scanId,
          });
          expect(logs.backendModelCalls.map((c) => c.status)).toEqual([200, 200]);
          expect(logs.backendRouteLogs).toHaveLength(1);
          expect(logs.backendRouteLogs[0].detail).toBe('used the backend route');
        });
      });

      await test.step('case 3: an unreachable gateway address fails over within the connect limit without touching the shared gateway', async () => {
        await withHeldReading(
          'dead-gateway',
          { platformOrgId: platformActor.organizationId, swapDeadDirectGateway: true },
          async ({ scanId, sandboxId }) => {
            const p1 = `c3-dead-1-${suffix}`;
            const first = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, p1) }]);
            expect(first.usingBackend).toBe(true);
            expect(first.results[0].status).toBe(200);
            expect(first.results[0].elapsedMs).toBeLessThan(10_000);
            expect(JSON.parse(first.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p1}` }]);
            expect(first.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
            expect(first.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

            const p2 = `c3-dead-2-${suffix}`;
            const second = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, p2) }]);
            expect(second.usingBackend).toBe(true);
            expect(second.results[0].status).toBe(200);
            expect(JSON.parse(second.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p2}` }]);
            expect(second.results[0].gatewayConnectsDelta).toBe(0);
            expect(second.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

            const health = await request.get(`${E2E.gatewayUrl}/healthz`);
            expect(health.status()).toBe(200);
            const sharedProbe = await request.post(MODEL_REPLAY_DIRECT, { data: { sandboxId } });
            expect(sharedProbe.status()).toBe(200);
            expect(((await sharedProbe.json()) as { status: number | null }).status).toBe(200);

            const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
              sandbox_id: sandboxId,
              scan_id: scanId,
            });
            expect(logs.backendModelCalls.map((c) => c.status)).toEqual([200, 200]);
            expect(logs.backendRouteLogs).toHaveLength(1);
          },
        );

        await withHeldReading(
          'stalled-gateway',
          {
            platformOrgId: platformActor.organizationId,
            swapStalledDirectGateway: true,
            connectTimeoutSeconds: 1.5,
          },
          async ({ scanId, sandboxId }) => {
            const p1 = `c3-stalled-1-${suffix}`;
            const first = await routeCalls(
              sandboxId,
              [{ body: messagesBody(READING_MODEL, p1) }],
              false,
              10,
            );
            expect(first.usingBackend).toBe(true);
            expect(first.results[0].status, first.results[0].error || first.results[0].body).toBe(200);
            expect(first.results[0].hasGatewayRequestId).toBe(false);
            expect(first.results[0].elapsedMs).toBeGreaterThanOrEqual(1200);
            expect(first.results[0].elapsedMs).toBeLessThan(7500);
            expect(JSON.parse(first.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p1}` }]);
            expect(first.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
            expect(first.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

            const p2 = `c3-stalled-2-${suffix}`;
            const second = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, p2) }]);
            expect(second.usingBackend).toBe(true);
            expect(second.results[0].status).toBe(200);
            expect(second.results[0].hasGatewayRequestId).toBe(false);
            expect(JSON.parse(second.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${p2}` }]);
            expect(second.results[0].gatewayConnectsDelta).toBe(0);
            expect(second.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

            const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
              sandbox_id: sandboxId,
              scan_id: scanId,
            });
            expect(logs.backendModelCalls.map((c) => c.status)).toEqual([200, 200]);
            expect(logs.backendRouteLogs).toHaveLength(1);
          },
        );
      });

      await test.step('case 4: a disallowed model is refused by gateway and backend, and later allowed calls stay direct', async () => {
        await withHeldReading('model-denied', { platformOrgId: platformActor.organizationId }, async ({ scanId, sandboxId, keyId }) => {
          const gwDenied = await routeCalls(sandboxId, [
            { target: 'gateway', body: messagesBody(DISALLOWED_MODEL, `c4-denied-gw-${suffix}`) },
          ]);
          expect(gwDenied.usingBackend).toBe(false);
          expect(gwDenied.results[0].status).toBe(403);
          expect(JSON.parse(gwDenied.results[0].body).error?.code).toBe('model_not_permitted');

          // Through ModelRoute: gateway refuses model_not_permitted, route checks backend once,
          // backend refuses reading_model_not_allowed too, so route does NOT move and does NOT log fallback.
          const routedDenied = await routeCalls(sandboxId, [
            { body: messagesBody(DISALLOWED_MODEL, `c4-denied-route-${suffix}`) },
          ]);
          expect(routedDenied.usingBackend).toBe(false);
          expect(routedDenied.results[0].status).toBe(403);
          expect(JSON.parse(routedDenied.results[0].body).error).toBe('reading_model_not_allowed');
          expect(routedDenied.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
          expect(routedDenied.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);

          const pOk = `c4-allowed-${suffix}`;
          const allowed = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, pOk) }]);
          expect(allowed.usingBackend).toBe(false);
          expect(allowed.results[0].status).toBe(200);
          expect(allowed.results[0].hasGatewayRequestId).toBe(true);
          expect(JSON.parse(allowed.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${pOk}` }]);
          expect(allowed.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
          expect(allowed.results[0].backendConnectsDelta).toBe(0);

          await expect.poll(async () => {
            const rows = await probe.pg<{ status_code: number; model: string }>(
              `SELECT status_code, model FROM agentcc_request_log
               WHERE organization_id = $1 AND api_key_id = $2 AND status_code = 200 AND deleted = false`,
              [platformActor.organizationId, keyId],
            );
            return rows.length;
          }, POLL.ASYNC_JOB).toBe(1);

          const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
            sandbox_id: sandboxId,
            scan_id: scanId,
          });
          expect(logs.backendModelCalls.map((c) => [c.status, c.error])).toEqual([[403, 'reading_model_not_allowed']]);
          expect(logs.backendRouteLogs).toEqual([]);
        });
      });

      await test.step('case 5: when the key grant cap is reached, the cap message comes back and no call reaches the backend', async () => {
        await withHeldReading('cap-reached', { platformOrgId: capPlatformActor.organizationId }, async ({ scanId, sandboxId }) => {
          const p1 = `c5-spend-${suffix}`;
          const first = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, p1) }]);
          expect(first.usingBackend).toBe(false);
          expect(first.results[0].status).toBe(200);
          expect(first.results[0].hasGatewayRequestId).toBe(true);

          const second = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, `c5-over-cap-${suffix}`) }]);
          expect(second.usingBackend).toBe(false);
          expect(second.results[0].status).toBe(402);
          const err = JSON.parse(second.results[0].body).error ?? {};
          expect(err.code).toBe('agent_key_budget_exhausted');
          expect(String(err.message || '').toLowerCase()).toContain('budget');
          expect(String(err.message || '').toLowerCase()).not.toContain('cannot be read');
          expect(second.results[0].gatewayConnectsDelta).toBeGreaterThanOrEqual(1);
          expect(second.results[0].backendConnectsDelta).toBe(0);

          const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
            sandbox_id: sandboxId,
            scan_id: scanId,
          });
          expect(logs.backendModelCalls).toEqual([]);
          expect(logs.backendRouteLogs).toEqual([]);
        });
      });

      await test.step('case 6: a reading that moves with several concurrent calls logs used the backend route once beside a direct launch log', async () => {
        await withHeldReading('concurrent', { platformOrgId: platformActor.organizationId }, async ({ scanId, sandboxId, keyId }) => {
          const revoked = await request.delete(`${E2E.gatewayUrl}/-/keys/${encodeURIComponent(keyId)}`, {
            headers: { Authorization: `Bearer ${E2E.gatewayAdminToken}` },
          });
          expect(revoked.status(), await revoked.text()).toBe(200);

          const beforeBurst = await routeStatus(sandboxId);
          const gatewayConnectsBefore = beforeBurst.connectCounts.gateway;

          const prompts = Array.from({ length: 5 }, (_, i) => `c6-concurrent-${i}-${suffix}`);
          const burst = await routeCalls(
            sandboxId,
            prompts.map((prompt) => ({ body: messagesBody(READING_MODEL, prompt) })),
            true,
          );
          expect(burst.usingBackend).toBe(true);
          expect(burst.connectCounts.gateway - gatewayConnectsBefore).toBeGreaterThanOrEqual(2);
          expect(burst.results.map((r) => r.status)).toEqual([200, 200, 200, 200, 200]);
          const echoes = burst.results
            .map((r) => JSON.parse(r.body).content?.[0]?.text as string)
            .sort();
          expect(echoes).toEqual(prompts.map((p) => `echo: ${p}`).sort());

          const pAfter = `c6-after-burst-${suffix}`;
          const afterBurst = await routeCalls(sandboxId, [{ body: messagesBody(READING_MODEL, pAfter) }]);
          expect(afterBurst.usingBackend).toBe(true);
          expect(afterBurst.results[0].status).toBe(200);
          expect(afterBurst.results[0].hasGatewayRequestId).toBe(false);
          expect(afterBurst.results[0].gatewayConnectsDelta).toBe(0);
          expect(afterBurst.results[0].backendConnectsDelta).toBeGreaterThanOrEqual(1);
          expect(JSON.parse(afterBurst.results[0].body).content).toEqual([{ type: 'text', text: `echo: ${pAfter}` }]);

          const logs = await actor.api.get<RouteLogsPayload>(READING_ROUTE_LOGS_PATH, {
            sandbox_id: sandboxId,
            scan_id: scanId,
          });
          expect(logs.launchLogs.map((l) => l.route)).toEqual(['direct']);
          expect(logs.backendModelCalls.map((c) => c.status)).toEqual([200, 200, 200, 200, 200, 200]);
          expect(logs.backendRouteLogs).toHaveLength(1);
          expect(logs.backendRouteLogs[0].detail).toBe('used the backend route');
          expect(JSON.stringify(logs.backendRouteLogs[0]).toLowerCase()).not.toContain('moved');
        });
      });
    } finally {
      await actor.api.post(READING_ROUTE_OVERRIDE_PATH, { reset: true }).catch(() => {});
    }
  },
);
