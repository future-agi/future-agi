import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedAgentSkillsScenario } from '../../lib/simulate-seed';

// frontend/src/routes/sections/dashboard.jsx: agents › connected/:agentId › skills.
const skillsTab = (agentId: string) => `/dashboard/agents/connected/${agentId}/skills`;
// frontend/src/routes/paths.js: skills detail page Agents tab.
const skillAgentsTab = (skillId: string) => `/dashboard/skills/${skillId}?tab=agents`;
// frontend/src/utils/axios.js agentDefinitions.changeVersion.
const changeVersionPath = (agentId: string) =>
  `/simulate/agent-definitions/${agentId}/versions/change/`;
const UI_READY = 60_000;

test(
  'SIM-E2E-069: attach library skill to a code agent version, verify reverse Agents tab, and show Unsupported for hosted agents',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-069',
      area: 'simulate',
      userGoal: 'A developer attaches a workspace library skill at the production label to a code agent, sees the new version and reverse Agents link, and sees hosted agents clearly marked unsupported',
      steps: [
        'seed a connected code agent, a hosted Vapi agent, and a published library skill with its production label on v1',
        'open the code agent Skills tab and attach the skill at the production label',
        'verify the version increments to v2 and the attached row shows Follows production · v1',
        'open the skill detail page Agents tab and verify the code agent appears',
        'open the hosted agent Skills tab and verify the Unsupported state',
      ],
      backendChecks: [
        'POST /simulate/agent-definitions/<id>/versions/change/ with kind=skills returns 202 with version_number 2 and resolved library_skills',
        'PG simulate_agent_version_skill holds the binding on version 2 with selector {"label": "production"}',
        'GET /model-hub/skills/<id>/ returns the attached agent in result.agents and used_by = 1',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    const seeded = seedAgentSkillsScenario({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    await testInfo.attach('seeded-agent-skills', {
      contentType: 'application/json',
      body: JSON.stringify(seeded),
    });

    await test.step('attach the library skill at production on the code agent Skills tab', async () => {
      await page.goto(skillsTab(seeded.codeAgentId), { waitUntil: 'domcontentloaded' });
      await expect(page.getByText('Activation · Observed')).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText('refund-triage', { exact: true })).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByText('skills/refund-triage/SKILL.md')).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByRole('button', { name: 'Add to library' })).toBeVisible({
        timeout: UI_READY,
      });

      await page.getByRole('button', { name: 'Attach skill' }).first().click();
      const dialog = page.getByRole('dialog');
      await expect(dialog.getByText('Attach skill').first()).toBeVisible({ timeout: UI_READY });

      // Wait for the workspace skill list to settle, then ensure our seeded skill is selected.
      const skillSelect = dialog.getByRole('combobox', { name: 'Skill' });
      await expect(skillSelect).toContainText(/\S/, { timeout: UI_READY });
      if (!(await skillSelect.innerText()).includes(seeded.skillName)) {
        await skillSelect.click();
        await page.getByRole('option', { name: new RegExp(seeded.skillName) }).click();
      }
      await expect(skillSelect).toContainText(seeded.skillName, { timeout: UI_READY });
      await expect(dialog.getByText('Follows production · v1')).toBeVisible({ timeout: UI_READY });

      const changed = page.waitForResponse(
        (res) =>
          res.url().endsWith(changeVersionPath(seeded.codeAgentId)) &&
          res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await dialog.getByRole('button', { name: 'Attach skill' }).click();
      const response = await changed;
      const responseText = await response.text();
      expect(response.status(), responseText).toBe(202);
      const payload = JSON.parse(responseText) as {
        created: boolean;
        version: {
          id: string;
          version_number: number;
          library_skills: Array<{ skill_name: string; display: string }>;
        };
      };
      expect(payload.created).toBe(true);
      expect(payload.version.version_number).toBe(2);
      expect(payload.version.library_skills).toEqual(
        expect.arrayContaining([
          expect.objectContaining({
            skill_name: seeded.skillName,
            display: 'Follows production · v1',
          }),
        ]),
      );

      await expect(dialog).not.toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole('link', { name: seeded.skillName })).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByText('Follows production · v1')).toBeVisible({
        timeout: UI_READY,
      });
    }, { timeout: UI_READY });

    await test.step('verify the Postgres binding row on version 2', async () => {
      const rows = await probe.pg<{
        skill_name: string;
        selector: { label?: string };
        version_number: number;
      }>(
        `SELECT s.name AS skill_name, avs.selector, av.version_number
           FROM simulate_agent_version_skill avs
           JOIN simulate_agent_version av ON av.id = avs.agent_version_id
           JOIN model_hub_hubskill s ON s.id = avs.skill_id
          WHERE av.agent_definition_id = $1 AND av.deleted = false
          ORDER BY av.version_number`,
        [seeded.codeAgentId],
      );
      expect(rows).toEqual([
        {
          skill_name: seeded.skillName,
          selector: { label: 'production' },
          version_number: 2,
        },
      ]);
    });

    await test.step('open the skill Agents tab and verify the code agent appears', async () => {
      await page.goto(skillAgentsTab(seeded.skillId), { waitUntil: 'domcontentloaded' });
      const agentLink = page.getByRole('link', { name: seeded.codeAgentName });
      await expect(agentLink).toBeVisible({ timeout: UI_READY });
      const agentRow = agentLink.locator('xpath=ancestor::div[contains(@class,"MuiStack-root")][3]');
      await expect(agentRow.getByText('Follows production · v1')).toBeVisible({
        timeout: UI_READY,
      });
      await expect(agentRow.getByText('Agent v2', { exact: true })).toBeVisible({
        timeout: UI_READY,
      });
      await expect(agentRow.getByText('No tracing project linked')).toBeVisible({
        timeout: UI_READY,
      });
    }, { timeout: UI_READY });

    await test.step('detach on v3 and roll back to v2 while preserving history', async () => {
      await page.goto(skillsTab(seeded.codeAgentId), { waitUntil: 'domcontentloaded' });
      await expect(page.getByRole('link', { name: seeded.skillName })).toBeVisible({
        timeout: UI_READY,
      });
      await page.getByRole('button', { name: 'Detach' }).click();
      const confirm = page.getByRole('dialog');
      await expect(confirm.getByText(`Detach ${seeded.skillName}?`)).toBeVisible({
        timeout: UI_READY,
      });
      const detached = page.waitForResponse(
        (res) =>
          res.url().endsWith(changeVersionPath(seeded.codeAgentId)) &&
          res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await confirm.getByRole('button', { name: 'Detach' }).click();
      const detachRes = await detached;
      expect(detachRes.status()).toBe(202);
      const detachBody = (await detachRes.json()) as {
        version: { version_number: number; library_skills: unknown[] };
      };
      expect(detachBody.version.version_number).toBe(3);
      expect(detachBody.version.library_skills).toEqual([]);
      await expect(page.getByText('No library skills attached')).toBeVisible({
        timeout: UI_READY,
      });

      // Roll back to v2 through the Versions tab and confirm v4 restores the skill.
      await page.getByRole('tab', { name: /Versions/ }).click();
      const v2Entry = page
        .getByTestId('version-entry')
        .filter({ has: page.getByTestId('version-label').filter({ hasText: /^v2$/ }) });
      await expect(v2Entry).toBeVisible({ timeout: UI_READY });
      await v2Entry.getByRole('button', { name: 'Roll back' }).click();
      const rollbackDialog = page.getByRole('dialog');
      await expect(rollbackDialog.getByText('Roll back to v2?')).toBeVisible({
        timeout: UI_READY,
      });
      const restored = page.waitForResponse(
        (res) =>
          res.url().includes(`/simulate/agent-definitions/${seeded.codeAgentId}/versions/`) &&
          res.url().endsWith('/restore/') &&
          res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await rollbackDialog.getByRole('button', { name: 'Roll back' }).click();
      const restoreRes = await restored;
      expect(restoreRes.status()).toBe(200);
      await expect(rollbackDialog).not.toBeVisible({ timeout: UI_READY });
      await page.getByRole('tab', { name: 'Skills' }).click();
      await expect(page.getByRole('link', { name: seeded.skillName })).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByText('Follows production · v1')).toBeVisible({
        timeout: UI_READY,
      });
    }, { timeout: UI_READY });

    await test.step('open the hosted agent Skills tab and verify Unsupported state and API refusal', async () => {
      await page.goto(skillsTab(seeded.hostedAgentId), { waitUntil: 'domcontentloaded' });
      await expect(page.getByText('Unsupported for this agent')).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByRole('button', { name: 'Attach skill' })).toHaveCount(0);

      let caught: ApiError | null = null;
      try {
        await actor.api.post(changeVersionPath(seeded.hostedAgentId), {
          kind: 'skills',
          attach: [{ skill_id: seeded.skillId, selector: { label: 'production' } }],
        });
      } catch (err) {
        if (err instanceof ApiError) caught = err;
        else throw err;
      }
      expect(caught).not.toBeNull();
      expect(caught?.status).toBe(400);
      expect((caught?.body as { code?: string })?.code).toBe('skills_unsupported');
    }, { timeout: UI_READY });
  },
);
