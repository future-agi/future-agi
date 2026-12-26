import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';

// Routes pinned from futureagi/simulate/urls.py.
const CREATE_AGENT = '/simulate/agent-definitions/create/';
const AGENT_DETAIL = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
const AGENT_DELETE = (agentId: string) => `/simulate/agent-definitions/${agentId}/delete/`;
const AGENT_OPERATIONS = (agentId: string) =>
  `/simulate/api/agent-definition-operations/${agentId}/`;
// An inbound Vapi agent without an API key needs a contact number, or the
// edit serializer refuses every later PATCH on it.
const CONTACT_NUMBER = '+14155551234';

interface AgentPayload {
  id: string;
  agent_name: string;
  provider: string | null;
  has_vapi_public_key: boolean;
}

interface CreateAgentResponse {
  agent: AgentPayload;
  exists: boolean;
}

interface CredentialRow {
  provider_type: string;
  api_secret: string;
  auth_enabled: string | null;
}

interface AgentDeletedRow {
  deleted: boolean;
}

function assertNoSecretLeaked(payload: unknown, ...secrets: string[]): void {
  const serialized = JSON.stringify(payload);
  for (const secret of secrets) {
    expect(serialized).not.toContain(secret);
  }
  expect(serialized).not.toContain('"vapi_public_key"');
  expect(serialized).not.toContain('"api_secret"');
}

test(
  'SIM-E2E-104: saving, keeping, rotating, and clearing a Vapi public key encrypts it at rest and exposes only has_vapi_public_key',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-104',
      area: 'simulate',
      userGoal:
        'A user configures, keeps, rotates, and clears a Vapi public key on a voice agent without ever seeing the raw or encrypted key in API responses',
      steps: [
        'POST /simulate/agent-definitions/create/ for a voice/vapi agent carrying a vapi_public_key',
        'PATCH /simulate/api/agent-definition-operations/{id}/ with a blank vapi_public_key to confirm the existing key stays stored',
        'PATCH /simulate/api/agent-definition-operations/{id}/ with a new vapi_public_key and inspect GET /simulate/agent-definitions/{id}/',
        'PATCH /simulate/api/agent-definition-operations/{id}/ with vapi_public_key=null to remove the stored key',
        'DELETE /simulate/agent-definitions/{id}/delete/ to clean up the created agent definition',
      ],
      backendChecks: [
        'create, patch, and detail responses set has_vapi_public_key=true while set and omit any secret key fields or plaintext secrets',
        'simulate_provider_credentials stores api_secret with an enc:: prefix and sets monitorPlan.controlAuthenticationEnabled=true in Postgres',
        'sending vapi_public_key=null clears api_secret to empty, flips controlAuthenticationEnabled=false, and returns has_vapi_public_key=false',
        'deleting the agent marks simulate_agent_definition.deleted=true',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    const suffix = redactionSafeSuffix(testInfo.workerIndex, Date.now());
    const firstKey = `e2e-vapi-pub-1-${suffix}`;
    const secondKey = `e2e-vapi-pub-2-${suffix}`;
    const agentName = `e2e-vapi-key-${suffix}`;
    const assistantId = `e2e-vapi-assistant-${suffix}`;

    const readCredentials = (agentId: string) =>
      probe.pg<CredentialRow>(
        `SELECT c.provider_type, c.api_secret,
                c.config_json #>> '{monitorPlan,controlAuthenticationEnabled}' AS auth_enabled
           FROM simulate_provider_credentials c
           JOIN simulate_agent_version v ON v.id = c.agent_version_id
          WHERE v.agent_definition_id = $1
            AND v.deleted = false
            AND c.deleted = false`,
        [agentId],
      );

    let createdAgentId: string | null = null;
    try {
      const created = await actor.api.post<CreateAgentResponse>(CREATE_AGENT, {
        agent_name: agentName,
        agent_type: 'voice',
        provider: 'vapi',
        assistant_id: assistantId,
        contact_number: CONTACT_NUMBER,
        commit_message: 'Create Vapi agent with write-only public key',
        languages: ['en'],
        vapi_public_key: firstKey,
      });
      createdAgentId = created.agent.id;
      expect(created.exists).toBe(false);
      expect(created.agent.provider).toBe('vapi');
      expect(created.agent.has_vapi_public_key).toBe(true);
      assertNoSecretLeaked(created, firstKey);

      const initialCreds = await readCredentials(createdAgentId);
      expect(initialCreds).toHaveLength(1);
      expect(initialCreds[0].provider_type).toBe('vapi');
      expect(initialCreds[0].api_secret.startsWith('enc::')).toBe(true);
      expect(initialCreds[0].api_secret).not.toContain(firstKey);
      expect(initialCreds[0].auth_enabled).toBe('true');

      const blankUpdate = await actor.api.patch<AgentPayload>(
        AGENT_OPERATIONS(createdAgentId),
        { vapi_public_key: '' },
      );
      expect(blankUpdate.has_vapi_public_key).toBe(true);
      assertNoSecretLeaked(blankUpdate, firstKey);
      const afterBlankCreds = await readCredentials(createdAgentId);
      expect(afterBlankCreds).toEqual(initialCreds);

      const rotated = await actor.api.patch<AgentPayload>(
        AGENT_OPERATIONS(createdAgentId),
        { vapi_public_key: secondKey },
      );
      expect(rotated.has_vapi_public_key).toBe(true);
      assertNoSecretLeaked(rotated, firstKey, secondKey);

      const rotatedCreds = await readCredentials(createdAgentId);
      expect(rotatedCreds).toHaveLength(1);
      expect(rotatedCreds[0].api_secret.startsWith('enc::')).toBe(true);
      expect(rotatedCreds[0].api_secret).not.toBe(initialCreds[0].api_secret);
      expect(rotatedCreds[0].api_secret).not.toContain(secondKey);

      const detail = await actor.api.get<AgentPayload>(AGENT_DETAIL(createdAgentId));
      expect(detail.has_vapi_public_key).toBe(true);
      assertNoSecretLeaked(detail, firstKey, secondKey, rotatedCreds[0].api_secret);

      const cleared = await actor.api.patch<AgentPayload>(
        AGENT_OPERATIONS(createdAgentId),
        { vapi_public_key: null },
      );
      expect(cleared.has_vapi_public_key).toBe(false);
      assertNoSecretLeaked(cleared, firstKey, secondKey);

      const clearedCreds = await readCredentials(createdAgentId);
      expect(clearedCreds).toHaveLength(1);
      expect(clearedCreds[0].api_secret).toBe('');
      expect(clearedCreds[0].auth_enabled).toBe('false');
    } finally {
      if (createdAgentId) {
        await actor.api.delete(AGENT_DELETE(createdAgentId));
        const rows = await probe.pg<AgentDeletedRow>(
          'SELECT deleted FROM simulate_agent_definition WHERE id = $1',
          [createdAgentId],
        );
        expect(rows).toEqual([{ deleted: true }]);
      }
    }
  },
);
