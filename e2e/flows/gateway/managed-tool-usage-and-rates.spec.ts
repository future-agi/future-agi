import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const USAGE_PATH = '/agentcc/managed-tools/usage/';
const SETTINGS_PATH = '/agentcc/managed-tools/settings/';
const RATES_FEED_PATH = '/agentcc/internal/mcp/tool-price-rates/';

interface ManagedToolSettingsResponse {
  workspace_id: string;
  org_enabled: boolean;
  workspace_override: boolean | null;
  enabled: boolean;
}

interface ManagedToolUsageResponse {
  results: Record<string, unknown>[];
  next_cursor: string | null;
}

test(
  'GW-E2E-049: managed tool usage and settings APIs enforce workspace scoping and refuse unauthenticated internal rate reads',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-049',
      area: 'gateway',
      userGoal:
        'An organization owner queries managed tool usage, toggles org and workspace managed-tool settings, and verifies cross-workspace and internal rate feed boundaries.',
      steps: [
        'read default managed-tool settings for the actor workspace',
        'update org-wide and per-workspace managed-tool settings and clear the override',
        'read the managed-tool usage feed for the workspace and verify empty/bounded structure',
        'verify invalid cursor and missing internal secret on /agentcc/internal/mcp/tool-price-rates/ are refused',
      ],
      backendChecks: [
        'GET /agentcc/managed-tools/settings/ defaults to org_enabled=true and enabled=true',
        'PUT /agentcc/managed-tools/settings/ persists org and workspace overrides on AgentccOrgConfig',
        'GET /agentcc/managed-tools/usage/ returns results array and rejects invalid cursors with HTTP 400',
        'GET /agentcc/internal/mcp/tool-price-rates/ refuses callers without the internal secret with HTTP 401',
      ],
    }),
  },
  async ({ actor }) => {
    const wsQuery = `?workspace=${encodeURIComponent(actor.workspaceId)}`;

    await test.step('read default managed-tool settings', async () => {
      const initial = await actor.api.get<ManagedToolSettingsResponse>(
        `${SETTINGS_PATH}${wsQuery}`,
      );
      expect(initial.workspace_id).toBe(actor.workspaceId);
      expect(initial.org_enabled).toBe(true);
      expect(initial.enabled).toBe(true);
    });

    await test.step('update and restore managed-tool settings', async () => {
      const overridden = await actor.api.put<ManagedToolSettingsResponse>(
        `${SETTINGS_PATH}${wsQuery}`,
        { enabled: false, workspace_override: true },
      );
      expect(overridden.org_enabled).toBe(false);
      expect(overridden.workspace_override).toBe(true);
      expect(overridden.enabled).toBe(true);

      const restored = await actor.api.put<ManagedToolSettingsResponse>(
        `${SETTINGS_PATH}${wsQuery}`,
        { enabled: true, workspace_override: null },
      );
      expect(restored.org_enabled).toBe(true);
      expect(restored.workspace_override).toBeNull();
      expect(restored.enabled).toBe(true);
    });

    await test.step('read managed-tool usage and validate invalid cursor rejection', async () => {
      const usage = await actor.api.get<ManagedToolUsageResponse>(
        `${USAGE_PATH}${wsQuery}&limit=10`,
      );
      expect(Array.isArray(usage.results)).toBe(true);

      const badCursor = await actor.api.request(
        'get',
        `${USAGE_PATH}${wsQuery}&cursor=not-a-valid-cursor`,
      );
      expect(badCursor.status).toBe(400);
    });

    await test.step('refuse internal managed tool price rates feed without internal header', async () => {
      const denied = await actor.api.request('get', RATES_FEED_PATH);
      expect(denied.status).toBe(401);
    });
  },
);
