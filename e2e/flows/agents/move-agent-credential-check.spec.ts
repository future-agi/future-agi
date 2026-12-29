import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHostedConnectionsAgent } from '../../lib/agent-connections-seed';

// frontend/src/utils/axios.js endpoints.agentDefinitions.changeVersion.
const CHANGE_VERSION = (agentId: string) => `/simulate/agent-definitions/${agentId}/versions/change/`;
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentConnectionsTab.tsx: the Reached at row and the Move
// button.
const REACH_ROW = 'connections-reach-row';
const MOVE_BUTTON = 'connections-move-button';
const VAPI_REACH = 'Vapi API';
// frontend/src/sections/agent-playground/connected/detail/MoveAgentDialog.tsx: the dialog's title, its LiveKit choice,
// its fields, its submit button and the toast of a move that waits for its key.
const MOVE_TITLE = 'Move to another platform or ID';
const LIVEKIT_CHOICE = 'move-platform-livekit';
const TARGET_FIELD = 'move-target-id-input';
const URL_FIELD = 'move-livekit-url-input';
const KEY_FIELD = 'move-api-key-input';
const SECRET_FIELD = 'move-api-secret-input';
const SUBMIT = 'move-agent-submit';
const WAITING = (agentName: string) => `The new key is being checked. ${agentName} moves to LiveKit once the key passes.`;
// frontend/src/sections/agent-playground/connected/detail/agentConnections.ts LIVE_MOVE_PLATFORMS_BY_CHANNEL.
const LIVEKIT_PROVIDER = 'livekit_bridge';
// futureagi/simulate/services/harness_credential_probes.py LIVEKIT_URL_REFUSED_MESSAGE.
const URL_REFUSED = 'Use the https or wss URL of a public LiveKit server.';
// futureagi/simulate/services/agent_versions.py _validate_move_credentials: the refusal's code.
const REFUSED_CODE = 'credentials_rejected';
const REFUSED_URL = 'http://127.0.0.1:7880';
const UI_READY = 60_000;

type RefusedBody = { code: string; details: { invalid: string[] } };
type WaitingBody = { created: boolean; version: { id: string; status: string } };
type DefinitionRow = { provider: string; assistant_id: string };
type VersionRow = { id: string; version_number: number; status: string; waiting_for: string | null };

test(
  'AGENT-E2E-037: moving a live agent to LiveKit is refused for a bad server URL and waits while the key is unchecked',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-037',
      area: 'agents',
      userGoal: 'A developer moving a live Vapi agent to LiveKit is told when the server address cannot be used, and when the key cannot be checked yet the agent keeps answering on Vapi until it passes',
      steps: [
        'seed a hosted Vapi agent with version 1 in production',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name and open it',
        'open Connections, press Move and choose LiveKit',
        'type an agent name, a key, a secret and a server address on this machine, and press Move to LiveKit',
        'read that the address cannot be used, change only the address to a server that cannot be reached, and press Move to LiveKit again',
        'read that the key is being checked, and reload the page',
      ],
      backendChecks: [
        'the first move is refused with 422 credentials_rejected naming LIVEKIT_URL, and makes no version',
        'the second move answers 202 with version 2 as a draft that waits for the new agent name',
        'the agent is stored on Vapi with its first assistant ID, and version 1 is still in production',
        'neither the key nor the secret is in an answer',
      ],
      browserChecks: [
        'the open dialog says which server URL to use after the refusal',
        'after the second move the dialog closes and the page says the agent moves once the key passes',
        'Connections still shows the Vapi assistant ID, also after a reload',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // The seed script (60 s), sign-in, the agent from the list, the refused move, the waiting move and the reload, each
    // UI_READY, and the PG reads.
    test.setTimeout(6 * UI_READY + 60_000);
    const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const targetName = `e2e-livekit-${token}`;
    const unreachableUrl = `wss://e2e-${token}.invalid`;
    const key = `API-e2e-not-real-${token}`;
    const secret = `secret-e2e-not-real-${token}`;

    const seed = await test.step('seed a live Vapi agent', async () => {
      const seeded = seedHostedConnectionsAgent({
        organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      });
      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({
          agentId: seeded.agentDefinitionId, agentName: seeded.agentName, firstVersionId: seeded.v1Id,
          assistantId: seeded.vapiAssistantId, targetName, unreachableUrl, organizationId: actor.organizationId,
        }, null, 2),
      });
      return seeded;
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const reachRow = page.getByTestId(REACH_ROW);
    const expectStillOnVapi = async () => {
      await expect(reachRow).toContainText(VAPI_REACH, { timeout: UI_READY });
      await expect(reachRow).toContainText(seed.vapiAssistantId, { timeout: UI_READY });
    };
    await test.step('open the agent\'s Connections from the Agents list', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(seed.agentName, { timeout: UI_READY });
      await page.getByRole('grid').getByText(seed.agentName, { exact: true }).click({ timeout: UI_READY });
      await page.getByRole('tab', { name: 'Connections', exact: true }).click({ timeout: UI_READY });
      await expectStillOnVapi();
    }, { timeout: UI_READY });

    const dialog = page.getByRole('dialog').filter({ hasText: MOVE_TITLE });
    const submitMove = async (livekitUrl: string) => {
      await dialog.getByTestId(URL_FIELD).fill(livekitUrl);
      const answered = page.waitForResponse(
        (response) => response.request().method() === 'POST'
          && new URL(response.url()).pathname === CHANGE_VERSION(seed.agentDefinitionId),
        { timeout: UI_READY },
      );
      await dialog.getByTestId(SUBMIT).click({ timeout: UI_READY });
      const response = await answered;
      const raw = await response.text();
      expect(response.request().postDataJSON()).toEqual({
        kind: 'move',
        provider: LIVEKIT_PROVIDER,
        assistant_id: targetName,
        secret_values: { LIVEKIT_URL: livekitUrl, LIVEKIT_API_KEY: key, LIVEKIT_API_SECRET: secret },
      });
      expect(raw).not.toContain(key);
      expect(raw).not.toContain(secret);
      return { status: response.status(), raw };
    };

    await test.step('ui: a server address that cannot be used is refused in the open dialog', async () => {
      await page.getByTestId(MOVE_BUTTON).click({ timeout: UI_READY });
      await dialog.getByTestId(LIVEKIT_CHOICE).click({ timeout: UI_READY });
      await dialog.getByTestId(TARGET_FIELD).fill(targetName);
      await dialog.getByTestId(KEY_FIELD).fill(key);
      await dialog.getByTestId(SECRET_FIELD).fill(secret);
      const refused = await submitMove(REFUSED_URL);
      await testInfo.attach('refused-move', { contentType: 'application/json', body: refused.raw });
      expect(refused.status, refused.raw).toBe(422);
      const { code, details } = JSON.parse(refused.raw) as RefusedBody;
      expect({ code, invalid: details.invalid }).toEqual({ code: REFUSED_CODE, invalid: ['LIVEKIT_URL'] });
      await expect(dialog.getByRole('alert')).toHaveText(URL_REFUSED, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const secondId = await test.step('ui: a server that cannot be reached leaves the move waiting', async () => {
      const waiting = await submitMove(unreachableUrl);
      await testInfo.attach('waiting-move', { contentType: 'application/json', body: waiting.raw });
      expect(waiting.status, waiting.raw).toBe(202);
      const { created, version } = JSON.parse(waiting.raw) as WaitingBody;
      expect({ created, status: version.status }).toEqual({ created: true, status: 'draft' });
      await expect(page.getByText(WAITING(seed.agentName), { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(dialog).toHaveCount(0, { timeout: UI_READY });
      return version.id;
    }, { timeout: UI_READY });

    await test.step('ui: Connections still shows the Vapi assistant, also after a reload', async () => {
      await expectStillOnVapi();
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expectStillOnVapi();
    }, { timeout: UI_READY });

    await test.step('storage: the agent is still on Vapi with version 1 in production', async () => {
      const definitions = await probe.pg<DefinitionRow>(
        `SELECT provider, assistant_id FROM simulate_agent_definition
          WHERE id = $1::uuid AND organization_id = $2::uuid AND deleted = false`,
        [seed.agentDefinitionId, actor.organizationId],
      );
      const versions = await probe.pg<VersionRow>(
        `SELECT v.id::text AS id, v.version_number, v.status,
                r.agent_payload->'pending_move'->>'target_id' AS waiting_for
           FROM simulate_agent_version v
           JOIN simulate_harness_agent_version_runtime r ON r.agent_version_id = v.id
          WHERE v.agent_definition_id = $1::uuid AND v.organization_id = $2::uuid AND v.deleted = false
          ORDER BY v.version_number`,
        [seed.agentDefinitionId, actor.organizationId],
      );
      await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify({ definitions, versions }, null, 2) });
      expect(definitions).toEqual([{ provider: 'vapi', assistant_id: seed.vapiAssistantId }]);
      expect(versions).toEqual([
        { id: seed.v1Id, version_number: 1, status: 'active', waiting_for: null },
        { id: secondId, version_number: 2, status: 'draft', waiting_for: targetName },
      ]);
    });
  },
);
