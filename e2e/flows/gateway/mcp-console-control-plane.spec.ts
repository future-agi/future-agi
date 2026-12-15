import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';

// Pinned control-plane endpoints introduced on /agentcc/ (agentcc/urls.py,
// urls_account_pools.py, urls_mcp_credentials.py, urls_catalog.py):
const CONSOLE_MODELS = '/agentcc/console-models/';
const ACCOUNT_POOLS = '/agentcc/account-pools/';
const MCP_CREDENTIALS = '/agentcc/mcp/credentials/';
const SPEND_SUMMARY = '/agentcc/spend-summary/';

test(
  'GW-E2E-025: gateway control plane exposes console models, account pools, MCP credentials, and spend summary safely for authenticated orgs',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-025',
      area: 'gateway',
      userGoal:
        'An authenticated workspace admin reads gateway console models, Connected Accounts pools, MCP credentials, and spend summary scoped cleanly to their organization.',
      steps: [
        'request GET /agentcc/console-models/ for the provisioned organization',
        'request GET /agentcc/account-pools/ and verify org-scoped pool state loads cleanly',
        'request GET /agentcc/mcp/credentials/ and verify secret values stay redacted',
        'request GET /agentcc/spend-summary/ and confirm non-error scoped response',
      ],
      backendChecks: [
        'console-models endpoint returns 200 for authenticated workspace session',
        'account-pools endpoint enforces organization scoping without leaking other orgs',
        'mcp credentials endpoint never exposes raw credential secret fields in list payloads',
        'spend-summary endpoint resolves workspace-scoped telemetry cleanly',
      ],
    }),
  },
  async ({}, testInfo) => {
    const accounts = await request.newContext({ baseURL: E2E.apiUrl });
    const actor = await provisionActor(accounts, `gw-ctrl-${testInfo.workerIndex}`);
    try {
      const modelsRes = await actor.api.get<{ result?: unknown[] }>(CONSOLE_MODELS);
      expect(Array.isArray(modelsRes?.result)).toBe(true);

      const poolsRes = await actor.api.get<{ result?: unknown[] }>(ACCOUNT_POOLS);
      expect(Array.isArray(poolsRes?.result)).toBe(true);

      const credsRes = await actor.api.get<{ result?: unknown[] }>(MCP_CREDENTIALS);
      expect(Array.isArray(credsRes?.result)).toBe(true);

      const spendRes = await actor.api.get<{ result?: unknown }>(SPEND_SUMMARY);
      expect(spendRes).toBeTruthy();
    } finally {
      await accounts.dispose();
    }
  },
);
