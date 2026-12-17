import { randomBytes } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { uploadAgentSource } from '../../lib/agent-source';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { knowledgeHeaders } from '../../lib/kb-upload';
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
      const source = await uploadAgentSource(request, actor);
      const response = await request.post(`${E2E.apiUrl}${SCAN_PATH}`, {
        headers, data: { kind: 'archive', archive_artifact_id: source.source_id },
      });
      expect(response.status(), await response.text()).toBe(202);
      scanId = (await response.json()).id;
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
