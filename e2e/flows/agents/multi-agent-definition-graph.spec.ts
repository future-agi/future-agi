import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedMultiAgentReading } from '../../lib/simulate-seed';

// frontend/src/utils/axios.js agentDefinitions.storedAgent.
const storedAgentPath = (agentId: string, versionId: string) =>
  `/simulate/agent-definitions/${agentId}/versions/${versionId}/agent/`;
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/agentDetailTabs.js DETAIL_TABS definition label.
const DEFINITION_TAB = 'Definition';
// frontend/src/sections/agent-playground/connected/detail/AgentFlowSection.jsx: the section's aria-label and title,
// each node's data-testid, the node's aria-label and the details list's aria-label.
const SECTION_LABEL = 'Agents';
const SECTION_TITLE = 'Agents · 3';
const NODE_TESTID = 'agent-flow-node';
const MAIN_NODE = 'Main, starts here. Hands off to Researcher, Writer';
const RESEARCHER_NODE = 'Researcher. Hands off to Main';
const WRITER_NODE = 'Writer. No hand-offs';
const detailsLabel = (name: string) => `${name} details`;
// AgentFlowSection.jsx PromptValue: a unit with no instructions; agentFlow.js roleOf: the first unit with workers.
const NO_PROMPT = 'No prompt found in the code';
const COORDINATOR = 'Coordinator · starts the conversation';
// frontend/src/sections/agent-playground/connected/detail/AgentDefinitionTab.jsx PromptPanel data-testid.
const SINGLE_PROMPT_TESTID = 'prompt-text';
const UI_READY = 60_000;

// futureagi/simulate/serializers/response/agent_setup.py StoredAgentResponseSerializer (the parts read here).
interface StoredAgentResponse {
  agent: {
    behaviour: { id: string; instructions: string | null; transitions: string[] }[];
  };
}

test(
  'AGENT-E2E-014: an agent whose code holds several agents shows them as a graph on its Definition tab, and picking one shows its prompt and hand-offs',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-014',
      area: 'agents',
      userGoal: 'A developer whose connected agent is made of several agents sees each agent, who starts the conversation and who hands off to whom on the Definition tab, and reads any one agent\'s prompt by picking it',
      steps: [
        'seed a connected agent read from its code with three agents: main hands off to researcher and writer, researcher hands back to main, writer has no prompt',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name and open it',
        'open the Definition tab',
        'see Agents · 3 with exactly three agent nodes, Main selected and marked as starting the conversation, and its prompt in the details',
        'pick Researcher in the graph and see its prompt and that it hands off to Main',
        'follow the Main hand-off link back to Main',
        'pick Writer and see that no prompt was found in the code',
      ],
      backendChecks: [
        'the stored-agent response the page received carries exactly main, researcher and writer in order, main handing off to researcher and writer and researcher to main',
        'the page shows the three agents and no single joined prompt panel',
        'the details show the minted main prompt for Main and the minted researcher prompt for Researcher',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(360_000);
    const seeded = seedMultiAgentReading({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    await testInfo.attach('seeded-agent', {
      contentType: 'application/json',
      body: JSON.stringify({ ...seeded, organizationId: actor.organizationId }),
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open the agent from the Agents list', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(seeded.agentName);
      await page.getByText(seeded.agentName, { exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL((url) => url.pathname.includes(`/agents/connected/${seeded.agentId}`), {
        timeout: UI_READY,
      });
    }, { timeout: UI_READY });

    let stored: StoredAgentResponse | undefined;
    await test.step('open the Definition tab', async () => {
      const response = page.waitForResponse(
        (r) => r.url().endsWith(storedAgentPath(seeded.agentId, seeded.versionId)) && r.request().method() === 'GET',
        { timeout: UI_READY });
      await page.getByRole('tab', { name: DEFINITION_TAB, exact: true }).click();
      const received = await response;
      const body = await received.text();
      expect(received.status(), body).toBe(200);
      stored = JSON.parse(body) as StoredAgentResponse;
    }, { timeout: UI_READY });

    await test.step('the response carries the three agents and their hand-offs', async () => {
      expect(stored?.agent.behaviour.map((unit) => [unit.id, unit.transitions])).toEqual([
        ['main', ['researcher', 'writer']],
        ['researcher', ['main']],
        ['writer', []],
      ]);
    });

    const section = page.getByRole('region', { name: SECTION_LABEL, exact: true });
    await test.step('the Definition tab shows the three agents with Main selected', async () => {
      await expect(section.getByText(SECTION_TITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(section.getByTestId(NODE_TESTID)).toHaveCount(3);
      await expect(section.getByRole('button', { name: MAIN_NODE, exact: true })).toHaveAttribute('aria-pressed', 'true');
      await expect(section.getByRole('button', { name: RESEARCHER_NODE, exact: true })).toHaveAttribute('aria-pressed', 'false');
      await expect(section.getByRole('button', { name: WRITER_NODE, exact: true })).toHaveAttribute('aria-pressed', 'false');
      await expect(page.getByTestId(SINGLE_PROMPT_TESTID)).toHaveCount(0);
      const details = page.getByLabel(detailsLabel('Main'), { exact: true });
      await expect(details.getByText(COORDINATOR, { exact: true })).toBeVisible();
      await expect(details.getByText(seeded.mainPrompt, { exact: true })).toBeVisible();
    }, { timeout: UI_READY });

    await test.step('pick Researcher and see its prompt and its hand-back to Main', async () => {
      await section.getByRole('button', { name: RESEARCHER_NODE, exact: true }).click();
      const details = page.getByLabel(detailsLabel('Researcher'), { exact: true });
      await expect(details.getByText(seeded.researcherPrompt, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(details.getByText(seeded.mainPrompt, { exact: true })).toHaveCount(0);
      await expect(details.getByRole('button')).toHaveText(['Main']);
    }, { timeout: UI_READY });

    await test.step('follow the hand-off back to Main', async () => {
      await page.getByLabel(detailsLabel('Researcher'), { exact: true }).getByRole('button', { name: 'Main', exact: true }).click();
      const details = page.getByLabel(detailsLabel('Main'), { exact: true });
      await expect(details.getByText(seeded.mainPrompt, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(section.getByRole('button', { name: MAIN_NODE, exact: true })).toHaveAttribute('aria-pressed', 'true');
    }, { timeout: UI_READY });

    await test.step('pick Writer and see that no prompt was found', async () => {
      await section.getByRole('button', { name: WRITER_NODE, exact: true }).click();
      const details = page.getByLabel(detailsLabel('Writer'), { exact: true });
      await expect(details.getByText(NO_PROMPT, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });
  },
);
