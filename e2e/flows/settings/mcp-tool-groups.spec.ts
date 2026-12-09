import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;
const TOOL_GROUPS_PATH = '/mcp/config/tool-groups/';
const TOOL_LIST_PATH = '/mcp/internal/tools/';
const TOOL_CALL_PATH = '/mcp/internal/tool-call/';

interface ToolGroupsEnvelope {
  status: boolean;
  result: { enabled_groups: string[] };
}
interface ToolListEnvelope {
  status: boolean;
  result: { tools: { name: string; category: string }[] };
}

test("SET-E2E-001: a person turns off a tool group for their own editor's MCP tools", {
  tag: ['@flow', '@smoke'],
  annotation: flowAnnotation({
    id: 'SET-E2E-001', area: 'settings',
    userGoal: "A person chooses which MCP tool groups their own editor gets in this workspace, without changing other members' editors",
    steps: ['open Settings MCP Server', "expand Your editor's tools in this workspace",
            'turn off Datasets & Knowledge Bases', 'save the selection'],
    backendChecks: [
      'GET /mcp/config/tool-groups/ equals the initial group set minus datasets',
      'PG mcp_server_mcptoolgroupconfig.enabled_groups equals that exact set for the actor connection',
      'GET /mcp/internal/tools/ equals the initial tool set minus all dataset tools',
      'POST /mcp/internal/tool-call/ list_datasets returns 403 while whoami and list_projects still succeed',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Navigation + accordion + save + 2 × UI_READY can outrun the 120s default
  // on a loaded stack; fail on the assertion that ran out instead.
  test.setTimeout(240_000);

  const config = await actor.api.get<{
    result: { id: string };
  }>('/mcp/config/');
  const initialGroups = await actor.api.get<ToolGroupsEnvelope>(TOOL_GROUPS_PATH);
  const initialTools = await actor.api.get<ToolListEnvelope>(TOOL_LIST_PATH);
  expect(initialGroups.result.enabled_groups).toContain('datasets');
  expect(initialGroups.result.enabled_groups).toContain('observability');
  const expectedGroups = initialGroups.result.enabled_groups
    .filter((group) => group !== 'datasets').sort();
  const expectedTools = initialTools.result.tools
    .filter((tool) => tool.category !== 'datasets').map((tool) => tool.name).sort();
  expect(initialTools.result.tools.find((tool) => tool.name === 'list_datasets')?.category)
    .toBe('datasets');
  expect(expectedTools).toContain('list_projects');
  await testInfo.attach('mcp-selection', {
    body: JSON.stringify({ connectionId: config.result.id, organizationId: actor.organizationId,
      initialGroups: initialGroups.result.enabled_groups, expectedGroups, expectedTools }),
    contentType: 'application/json',
  });

  await test.step('UI: open MCP Server and restrict the datasets group', async () => {
    await page.goto('/dashboard/settings/mcp-server', { waitUntil: 'domcontentloaded' });
    await expect(page.getByText('MCP Server', { exact: true }).first())
      .toBeVisible({ timeout: UI_READY });

    // The section is a collapsed accordion named for the person's own editor in this workspace (e0db1ef7).
    const section = page.getByRole('button', { name: /^Your editor's tools in / });
    await expect(section).toBeVisible({ timeout: UI_READY });
    if ((await section.getAttribute('aria-expanded')) !== 'true') await section.click();
    await expect(section).toHaveAttribute('aria-expanded', 'true', { timeout: UI_READY });
    await expect(page.getByText("Only affects your own editor. It does not change other members' editors."))
      .toBeVisible({ timeout: UI_READY });
    // One row per group: its name and its switch, which reads as a checkbox.
    const datasetsRow = page.locator('div').filter({
      has: page.getByText('Datasets & Knowledge Bases', { exact: true }),
    }).filter({ has: page.getByRole('checkbox') }).last();
    await expect(datasetsRow.getByRole('checkbox')).toBeChecked({ timeout: UI_READY });
    await datasetsRow.getByRole('checkbox').click();
    await expect(datasetsRow.getByRole('checkbox')).not.toBeChecked({ timeout: UI_READY });

    // The PUT is the proof the selection was sent. A click can land while the
    // panel re-renders and send nothing; the button then stays, so click it
    // once more and record that it took a second click.
    const saveButton = page.getByRole('button', { name: 'Save changes' });
    const isSave = (r: Response) =>
      r.request().method() === 'PUT' && new URL(r.url()).pathname.endsWith(TOOL_GROUPS_PATH);
    let saved = page.waitForResponse(isSave, { timeout: 15_000 });
    await saveButton.click();
    let response = await saved.catch(() => null);
    if (!response) {
      // A slow first save shows "Saving..." instead; then only wait for it.
      saved = page.waitForResponse(isSave, { timeout: UI_READY });
      if (await saveButton.isVisible()) {
        testInfo.annotations.push({ type: 'save-reclick', description: 'no PUT after the first click' });
        await saveButton.click();
      }
      response = await saved;
    }
    expect(response.status(), `PUT ${TOOL_GROUPS_PATH}: ${await response.text()}`)
      .toBeLessThan(300);
    await expect(page.getByText('Tool groups updated successfully'))
      .toBeVisible({ timeout: 10_000 });
    await expect(saveButton).toBeHidden({ timeout: UI_READY });
  });

  await test.step('API: tool-groups and tool list match the saved selection', async () => {
    const groups = await actor.api.get<ToolGroupsEnvelope>(TOOL_GROUPS_PATH);
    expect(groups.status).toBe(true);
    expect([...groups.result.enabled_groups].sort()).toEqual(expectedGroups);

    const listed = await actor.api.get<ToolListEnvelope>(TOOL_LIST_PATH);
    const names = listed.result.tools.map((tool) => tool.name);
    expect(listed.status).toBe(true);
    expect(names.sort()).toEqual(expectedTools);
  });

  await test.step('storage: PG preserves every unaffected group for the actor connection', async () => {
    const rows = await probe.pg<{ enabled_groups: string[] }>(
      `SELECT c.enabled_groups
         FROM mcp_server_mcptoolgroupconfig c
         JOIN mcp_server_mcpconnection conn ON c.connection_id = conn.id
        WHERE conn.organization_id = $1
          AND conn.id = $2
          AND conn.deleted = false
          AND c.deleted = false`,
      [actor.organizationId, config.result.id],
    );
    expect(rows).toHaveLength(1);
    expect([...rows[0].enabled_groups].sort()).toEqual(expectedGroups);
  });

  await test.step('API: disabled group is 403; unaffected tools still run', async () => {
    for (const tool_name of ['whoami', 'list_projects']) {
      const result = await actor.api.post<{ status: boolean }>(
        TOOL_CALL_PATH, { tool_name, params: {} },
      );
      expect(result.status).toBe(true);
    }

    let disabled: unknown;
    try {
      await actor.api.post(
        TOOL_CALL_PATH, { tool_name: 'list_datasets', params: {} },
      );
    } catch (err) {
      disabled = err;
    }
    expect(disabled).toBeInstanceOf(ApiError);
    expect((disabled as ApiError).status).toBe(403);
  });
});
