import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { seedHostedConnectionsAgent } from '../../lib/agent-connections-seed';

// frontend/src/routes/sections/dashboard.jsx: agents › connected/:agentId › connections.
const CONNECTIONS_TAB = (agentId: string) => `/dashboard/agents/connected/${agentId}/connections`;
// frontend/src/utils/axios.js endpoints.agentDefinitions.detail / changeVersion.
const AGENT_DETAIL = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
const CHANGE_VERSION = (agentId: string) => `/simulate/agent-definitions/${agentId}/versions/change/`;
const ENVIRONMENTS = '/simulate/api/harness-environments/';
// e2e/README.md first-paint budget.
const UI_READY = 60_000;

interface VersionRow {
  id: string;
  version_number: number;
  status: string;
}

interface CredRow {
  agent_version_id: string;
  provider_type: string;
}

interface AgentDefRow {
  id: string;
  provider: string;
  assistant_id: string;
  api_key: string;
}

test(
  'SIM-E2E-068: an agent Connections tab shows reach, masked key, tracing project, named delete blockers, and moves across platforms without losing versions',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-068',
      area: 'simulate',
      userGoal: 'A developer inspects a hosted agent on its Connections tab, verifies its key stays masked and its blocking environment is named before delete, and moves the agent to another platform while preserving version history',
      steps: [
        'seed a hosted Vapi agent with encrypted v1 credentials, a linked Observe tracing project, and one environment testing v1',
        'open the agent page on its Connections tab',
        'verify the reach row, masked API key, linked tracing project, and named blocking environment keeping Delete agent disabled',
        'open Move…, select Retell AI, enter the new agent ID and fresh API key, and submit Move to Retell AI',
        'confirm the Connections tab updates to Retell AI and the new ID while keeping the same agent and environment link',
      ],
      backendChecks: [
        'GET /simulate/agent-definitions/{id}/ and POST /versions/change/ (kind=move) never return raw Vapi or Retell API keys',
        'POST /simulate/agent-definitions/{id}/versions/change/ with kind=move answers 202 and updates simulate_agent_definition.provider to retell and assistant_id to the new ID with api_key cleared',
        'PG simulate_agent_version holds two non-deleted versions (v1 archived, v2 active) on the same agent_definition_id',
        'PG simulate_provider_credentials isolates v1 (vapi) and v2 (retell) credentials by version',
      ],
      browserChecks: [
        'neither raw secret string ever appears in the rendered page',
        'the delete section names the blocking environment with a link to it and keeps Delete agent disabled',
        'Move to Retell AI stays disabled until the new platform API key is entered',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(240_000);
    // Suppress third-party analytics; product traffic still reaches the real stack.
    const allowedOrigins = new Set([new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin]);
    await page.route('**/*', (route) =>
      allowedOrigins.has(new URL(route.request().url()).origin) ? route.continue() : route.abort(),
    );

    const seed = seedHostedConnectionsAgent({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    // Keep minted secrets out of report attachments.
    await testInfo.attach('seeded-connections-agent', {
      contentType: 'application/json',
      body: JSON.stringify(
        {
          agentDefinitionId: seed.agentDefinitionId,
          agentName: seed.agentName,
          v1Id: seed.v1Id,
          vapiAssistantId: seed.vapiAssistantId,
          retellAgentId: seed.retellAgentId,
          observeProjectId: seed.observeProjectId,
          observeProjectName: seed.observeProjectName,
          environmentId: seed.environmentId,
          environmentName: seed.environmentName,
          organizationId: actor.organizationId,
        },
        null,
        2,
      ),
    });

    await test.step('open Connections tab and verify real responses hide raw secrets', async () => {
      const detailPromise = page.waitForResponse(
        (r) => new URL(r.url()).pathname === AGENT_DETAIL(seed.agentDefinitionId) && r.request().method() === 'GET',
        { timeout: UI_READY },
      );
      const envsPromise = page.waitForResponse(
        (r) => {
          const url = new URL(r.url());
          return (
            r.request().method() === 'GET'
            && url.pathname === ENVIRONMENTS
            && url.searchParams.get('agent_definition_id') === seed.agentDefinitionId
          );
        },
        { timeout: UI_READY },
      );

      await page.goto(CONNECTIONS_TAB(seed.agentDefinitionId), { waitUntil: 'domcontentloaded' });
      const [detailResp, envsResp] = await Promise.all([detailPromise, envsPromise]);
      const detailText = await detailResp.text();
      expect(detailResp.status(), detailText).toBe(200);
      expect(envsResp.status()).toBe(200);
      expect(detailText).not.toContain(seed.vapiSecret);
    }, { timeout: UI_READY * 2 });

    await test.step('verify reach, masked key, tracing project, and named delete blocker', async () => {
      await expect(page.getByRole('tab', { name: 'Connections', exact: true })).toHaveAttribute(
        'aria-selected',
        'true',
        { timeout: UI_READY },
      );
      const reachRow = page.getByTestId('connections-reach-row');
      await expect(reachRow).toContainText('Vapi API', { timeout: UI_READY });
      await expect(reachRow).toContainText(seed.vapiAssistantId);

      const keyRow = page.getByTestId('connections-key-row');
      await expect(keyRow).toBeVisible();
      await expect(keyRow).toContainText('9042');
      await expect(page.getByTestId('connections-replace-key-button')).toBeVisible();

      const tracingRow = page.getByTestId('connections-tracing-row');
      await expect(tracingRow).toContainText(seed.observeProjectName);

      const blockerReason = page.getByTestId('delete-blocked-reason');
      await expect(blockerReason).toContainText(seed.environmentName, { timeout: UI_READY });
      const blockerLink = page.getByTestId('delete-blocker-links').getByRole('link', { name: seed.environmentName });
      await expect(blockerLink).toHaveAttribute('href', `/dashboard/simulate/environments/${seed.environmentId}`);
      await expect(page.getByTestId('connections-delete-button')).toBeDisabled();

      const bodyText = await page.locator('body').innerText();
      expect(bodyText).not.toContain(seed.vapiSecret);
    }, { timeout: UI_READY });

    await test.step('move agent from Vapi to Retell AI via Move… dialog', async () => {
      await page.getByTestId('connections-move-button').click();
      await expect(page.getByText('Move to another platform or ID')).toBeVisible({ timeout: UI_READY });

      await page.getByTestId('move-platform-retell').click();
      await page.getByTestId('move-target-id-input').fill(seed.retellAgentId);

      const submitBtn = page.getByTestId('move-agent-submit');
      await expect(submitBtn).toHaveText('Move to Retell AI');
      await expect(submitBtn).toBeDisabled();

      await page.getByTestId('move-api-key-input').fill(seed.retellSecret);
      await expect(submitBtn).toBeEnabled();

      const movePromise = page.waitForResponse(
        (r) => new URL(r.url()).pathname === CHANGE_VERSION(seed.agentDefinitionId) && r.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await submitBtn.click();
      const moveResp = await movePromise;
      const moveText = await moveResp.text();
      expect(moveResp.status(), moveText).toBe(202);
      expect(moveText).not.toContain(seed.retellSecret);
      expect(moveText).not.toContain(seed.vapiSecret);
    }, { timeout: UI_READY * 2 });

    await test.step('verify UI reflects Retell AI and hides both secrets', async () => {
      const reachRow = page.getByTestId('connections-reach-row');
      await expect(reachRow).toContainText('Retell AI API', { timeout: UI_READY });
      await expect(reachRow).toContainText(seed.retellAgentId, { timeout: UI_READY });
      await expect(page.getByTestId('connections-key-row')).toContainText('4411', { timeout: UI_READY });
      await expect(page.getByTestId('delete-blocked-reason')).toContainText(seed.environmentName);

      const bodyText = await page.locator('body').innerText();
      expect(bodyText).not.toContain(seed.vapiSecret);
      expect(bodyText).not.toContain(seed.retellSecret);
    }, { timeout: UI_READY });

    await test.step('storage: agent ID, version history, and per-version credentials are preserved', async () => {
      const defs = await probe.pg<AgentDefRow>(
        `SELECT id::text, provider, COALESCE(assistant_id, '') AS assistant_id, COALESCE(api_key, '') AS api_key
           FROM simulate_agent_definition
          WHERE id = $1`,
        [seed.agentDefinitionId],
      );
      expect(defs).toEqual([
        {
          id: seed.agentDefinitionId,
          provider: 'retell',
          assistant_id: seed.retellAgentId,
          api_key: '',
        },
      ]);

      const versions = await probe.pg<VersionRow>(
        `SELECT id::text, version_number, status
           FROM simulate_agent_version
          WHERE agent_definition_id = $1 AND deleted = false
          ORDER BY version_number ASC`,
        [seed.agentDefinitionId],
      );
      expect(versions).toHaveLength(2);
      expect(versions[0]).toEqual({ id: seed.v1Id, version_number: 1, status: 'archived' });
      expect(versions[1].version_number).toBe(2);
      expect(versions[1].status).toBe('active');

      const creds = await probe.pg<CredRow>(
        `SELECT agent_version_id::text, provider_type
           FROM simulate_provider_credentials
          WHERE agent_version_id = ANY($1::uuid[])
          ORDER BY created_at ASC`,
        [[versions[0].id, versions[1].id]],
      );
      expect(creds).toEqual([
        { agent_version_id: versions[0].id, provider_type: 'vapi' },
        { agent_version_id: versions[1].id, provider_type: 'retell' },
      ]);
    });
  },
);
