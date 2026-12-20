import type { APIResponse } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless API-level flow for personal API key scopes (accounts/serializers/org_api_key.py
// CreateSecretKeySerializer, accounts/key_scopes.py, accounts/views/keys.py SecretKeyAPIViewSet).
const CREATE_KEY = '/accounts/key/generate_secret_key/';
const LIST_KEYS = '/accounts/key/get_secret_keys/';
const DISABLE_KEY = '/accounts/key/disable_key/';
// e2e/stack/backend/urls_e2e.py mounts tracer.views.public_query.PublicProjectListView
// (permission_classes = [IsAuthenticated, RequiresKeyScope(SCOPE_OBSERVE_READ)]).
const OBSERVE_READ_PROJECTS = '/tracer/e2e/public-projects/';

interface CreatedKey {
  status: boolean;
  result: {
    key_id: string;
    key_name: string;
    api_key: string;
    secret_key: string;
    scope: string;
  };
}

interface SecretKeyRow {
  id: string;
  key_name: string;
  enabled: boolean;
  scope?: string;
}

interface SecretKeyListEnvelope {
  status: boolean;
  result: {
    table: SecretKeyRow[];
  };
}

interface PublicProjectsEnvelope {
  data: Array<{ id: string; name: string; trace_type: string; created_at: string }>;
  next_cursor: string | null;
  has_more: boolean;
}

async function readJson(response: APIResponse) {
  return {
    status: response.status(),
    json: await response.json().catch(() => null),
  };
}

test('SET-E2E-017: an observe:read personal API key reads public Observe projects (200) and is refused on write endpoints (403)', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-017',
    area: 'settings',
    userGoal: 'Create a read-only observe:read personal API key, verify it can read Observe projects with HTTP 200, confirm write/mutation calls outside observe:read are refused with HTTP 403, and revoke the key cleanly.',
    steps: [
      'create a personal API key with scope observe:read through /accounts/key/generate_secret_key/',
      'confirm the created key reports scope observe:read in the list endpoint and Postgres',
      'call the Observe public projects read endpoint with the observe:read key and verify HTTP 200',
      'call a write/mutation endpoint outside observe:read with the observe:read key and verify HTTP 403',
      'disable the created key in cleanup and confirm it is disabled in Postgres',
    ],
    backendChecks: [
      'POST /accounts/key/generate_secret_key/ persists scope=observe:read on accounts_orgapikey and returns it in the create and list responses.',
      'GET /tracer/e2e/public-projects/ (PublicProjectListView with RequiresKeyScope(observe:read)) returns HTTP 200 with a project page payload for the scoped key.',
      'POST /accounts/key/generate_secret_key/ with the observe:read key is refused with HTTP 403 (api_key_scope_refused) and inserts no key row.',
      'POST /accounts/key/disable_key/ disables the key in accounts_orgapikey during cleanup.',
    ],
  }),
}, async ({ actor, probe, request }, testInfo) => {
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const keyName = `e2e-observe-read-${suffix}`;
  const deniedKeyName = `${keyName}-denied`;
  let createdKeyId: string | null = null;
  let disabled = false;

  try {
    const created = await test.step('API: create an observe:read personal API key', async () => {
      const reply = await actor.api.post<CreatedKey>(CREATE_KEY, {
        key_name: keyName,
        scope: 'observe:read',
      });
      expect(reply.status).toBe(true);
      expect(reply.result.key_name).toBe(keyName);
      expect(reply.result.scope).toBe('observe:read');
      expect(reply.result.api_key).toBeTruthy();
      expect(reply.result.secret_key).toBeTruthy();
      return reply.result;
    });

    createdKeyId = created.key_id;
    await testInfo.attach('scoped-key-meta', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        keyId: created.key_id,
        keyName,
        scope: created.scope,
      }),
    });

    await test.step('API & storage: observe:read scope is listed and persisted in Postgres', async () => {
      const listed = await actor.api.get<SecretKeyListEnvelope>(
        `${LIST_KEYS}?search=${encodeURIComponent(keyName)}`,
      );
      expect(listed.status).toBe(true);
      const match = listed.result.table.find((row) => row.id === created.key_id);
      expect(match).toBeDefined();
      expect(match?.scope).toBe('observe:read');
      expect(match?.enabled).toBe(true);

      const rows = await probe.pg<{ scope: string; enabled: boolean }>(
        'SELECT scope, enabled FROM accounts_orgapikey WHERE id::text = $1 AND organization_id::text = $2',
        [created.key_id, actor.organizationId],
      );
      expect(rows).toEqual([{ scope: 'observe:read', enabled: true }]);
    });

    const scopedHeaders = {
      'X-Api-Key': created.api_key,
      'X-Secret-Key': created.secret_key,
      'X-Organization-Id': actor.organizationId,
      'X-Workspace-Id': actor.workspaceId,
    };

    await test.step('API: observe:read key reads Observe public projects with HTTP 200', async () => {
      const res = await request.get(`${E2E.apiUrl}${OBSERVE_READ_PROJECTS}`, {
        headers: scopedHeaders,
        failOnStatusCode: false,
      });
      const { status, json } = await readJson(res);
      expect(status, `GET ${OBSERVE_READ_PROJECTS} returned ${status}`).toBe(200);
      const page = json as PublicProjectsEnvelope;
      expect(Array.isArray(page.data)).toBe(true);
      expect(typeof page.has_more).toBe('boolean');
    });

    await test.step('API: observe:read key is refused with HTTP 403 on write/mutation endpoint', async () => {
      const res = await request.post(`${E2E.apiUrl}${CREATE_KEY}`, {
        headers: scopedHeaders,
        data: { key_name: deniedKeyName },
        failOnStatusCode: false,
      });
      const { status, json } = await readJson(res);
      expect(status, `POST ${CREATE_KEY} with observe:read key must return 403`).toBe(403);
      expect(JSON.stringify(json)).toContain('api_key_scope_refused');
      expect(JSON.stringify(json).includes(created.api_key)).toBe(false);
      expect(JSON.stringify(json).includes(created.secret_key)).toBe(false);

      const deniedRows = await probe.pg<{ n: string }>(
        'SELECT count(*)::text AS n FROM accounts_orgapikey WHERE name = $1 AND organization_id::text = $2',
        [deniedKeyName, actor.organizationId],
      );
      expect(deniedRows).toEqual([{ n: '0' }]);
    });

    await test.step('API & storage: disable the created key and verify Postgres state', async () => {
      await actor.api.post(DISABLE_KEY, { key_id: created.key_id });
      disabled = true;
      const rows = await probe.pg<{ enabled: boolean }>(
        'SELECT enabled FROM accounts_orgapikey WHERE id::text = $1 AND organization_id::text = $2',
        [created.key_id, actor.organizationId],
      );
      expect(rows).toEqual([{ enabled: false }]);
    });
  } finally {
    if (createdKeyId && !disabled) {
      await actor.api.post(DISABLE_KEY, { key_id: createdKeyId }).catch(() => {});
    }
  }
});
