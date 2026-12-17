import { test, expect } from '../../lib/fixtures';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';

const PROVIDER_CREDENTIALS = '/agentcc/provider-credentials/';
const CONSOLE_MODELS = '/agentcc/console-models/';

interface ConsoleModelRow {
  model: string;
  provider: string;
  top: boolean;
  top_rank: number | null;
}

interface ConsoleModelsResponse {
  status: boolean;
  result: {
    models: ConsoleModelRow[];
    total: number;
    truncated: boolean;
  };
}

interface ProviderCredentialResponse {
  result: {
    id: string;
    provider_name: string;
  };
}

test(
  'GW-E2E-029: Console model ranking prioritizes current frontier families and semantic versions over legacy numeric/date ids',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-029',
      area: 'gateway',
      userGoal:
        'A user configuring BYOK models sees current frontier models (GPT-6, Mythos, Fable, Gemini 4, Grok 4.7, Mistral Large 4-0) ranked ahead of legacy higher-digit or calendar-stamped versions (grok-4.20, mistral-large-2512)',
      steps: [
        'verify unauthenticated access to /agentcc/console-models/ is refused',
        'provision an isolated organization and register a provider with current frontier and legacy versioned model ids',
        'fetch /agentcc/console-models/ for the provisioned organization',
      ],
      backendChecks: [
        'unauthenticated GET /agentcc/console-models/ returns 401 or 403',
        'POST /agentcc/provider-credentials/ persists the provider credential for the isolated organization',
        'GET /agentcc/console-models/ marks GPT-6, Mythos, Fable, Gemini 4, Grok 4.7, and Mistral Large 4-0 with top=true and valid top_rank while ordering them ahead of grok-4.20 and mistral-large-2512',
      ],
    }),
  },
  async ({}, testInfo) => {
    const anon = await newBackendRequest({ baseURL: E2E.apiUrl });
    const unauthResp = await anon.get(CONSOLE_MODELS);
    expect([401, 403]).toContain(unauthResp.status());

    try {
      const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
      const actor = await provisionActor(anon, `gw-console-rank-${suffix}`);
      const providerName = `e2e-rank-${suffix}`;
      const modelsList = [
        'gpt-6.2-sol',
        'claude-mythos-5.2',
        'claude-fable-5.2',
        'gemini-4-neon',
        'grok-4.7',
        'grok-4.20',
        'mistral-large-4-0',
        'mistral-large-2512',
      ];

      const created = await actor.api.post<ProviderCredentialResponse>(
        PROVIDER_CREDENTIALS,
        {
          provider_name: providerName,
          credentials: { api_key: `e2e-key-${suffix}` },
          base_url: `https://e2e-rank-${suffix}.invalid`,
          api_format: 'openai',
          models_list: modelsList,
        },
      );
      expect(created.result.provider_name).toBe(providerName);

      const response = await actor.api.get<ConsoleModelsResponse>(CONSOLE_MODELS);
      expect(response.status).toBe(true);
      const rows = response.result.models;
      const byModel = new Map(rows.map((r) => [r.model, r]));
      const order = rows.map((r) => r.model);

      for (const expectedTop of [
        'gpt-6.2-sol',
        'claude-mythos-5.2',
        'claude-fable-5.2',
        'gemini-4-neon',
        'grok-4.7',
        'mistral-large-4-0',
      ]) {
        const entry = byModel.get(expectedTop);
        expect(entry, `missing model ${expectedTop}`).toBeDefined();
        expect(entry?.top).toBe(true);
        expect(entry?.top_rank).toBeGreaterThanOrEqual(1);
        expect(entry?.top_rank).toBeLessThanOrEqual(12);
      }

      for (const legacy of ['grok-4.20', 'mistral-large-2512']) {
        const entry = byModel.get(legacy);
        expect(entry, `missing legacy model ${legacy}`).toBeDefined();
        expect(entry?.top).toBe(false);
        expect(entry?.top_rank).toBeNull();
      }

      expect(order.indexOf('grok-4.7')).toBeLessThan(order.indexOf('grok-4.20'));
      expect(order.indexOf('mistral-large-4-0')).toBeLessThan(
        order.indexOf('mistral-large-2512'),
      );
    } finally {
      await anon.dispose();
    }
  },
);
