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
// each node's data-testid, and the hand-offs note's data-testid and copy.
const SECTION_LABEL = 'Agents';
const SECTION_TITLE = 'Agents · 3';
const NODE_TESTID = 'agent-flow-node';
const NOTE_TESTID = 'agent-flow-note';
const NOTE_TEXT = "Hand-offs between these agents weren't found in the code.";
// frontend/src/sections/agent-playground/connected/detail/definitionRows.js storedAgentRows: the Tools row's label
// for the seed's two tools, the Gaps row's label, and sentence("flow_not_described").
const TOOLS_ROW = 'Tools · 2';
const GAPS_ROW = 'Gaps';
const FLOW_GAP_TEXT = 'Flow not described';
// futureagi/simulate/services/agent_setup.py reading gap code; e2e/lib/simulate-seed.ts with handoffsFound: false.
const FLOW_NOT_DESCRIBED = 'flow_not_described';
const UI_READY = 60_000;

// futureagi/simulate/serializers/response/agent_setup.py StoredAgentResponseSerializer (the parts read here).
interface StoredAgentResponse {
  agent: {
    behaviour: { id: string; transitions: string[] }[];
    gaps: string[];
  };
}

test(
  'AGENT-E2E-015: an agent whose code holds several agents with hand-offs the reading could not find says so once on its Definition tab, not again under Gaps',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-015',
      area: 'agents',
      userGoal: 'A developer whose connected agent is made of several agents, with hand-offs the reading could not find, is told so once on the Definition tab and not again in a Gaps row',
      steps: [
        'seed a connected agent read from its code with three agents, main, researcher and writer, no hand-offs and the reading gap flow_not_described',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name and open it',
        'open the Definition tab',
        'see Agents · 3 with exactly three agent nodes and the note that hand-offs were not found in the code, once',
        'see no Gaps row and no Flow not described anywhere on the tab',
      ],
      backendChecks: [
        'the stored-agent response the page received carries main, researcher and writer with no transitions and gaps exactly flow_not_described',
        'the page shows the hand-offs note exactly once',
        'the page shows no Gaps row and no Flow not described',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(360_000);
    const seeded = seedMultiAgentReading({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      handoffsFound: false,
    });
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

    await test.step('the response carries three agents with no hand-offs and the flow gap', async () => {
      expect(stored?.agent.behaviour.map((unit) => [unit.id, unit.transitions])).toEqual([
        ['main', []],
        ['researcher', []],
        ['writer', []],
      ]);
      expect(stored?.agent.gaps).toEqual([FLOW_NOT_DESCRIBED]);
    });

    const section = page.getByRole('region', { name: SECTION_LABEL, exact: true });
    await test.step('the Definition tab shows the three agents and the hand-offs note once', async () => {
      await expect(section.getByText(SECTION_TITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(section.getByTestId(NODE_TESTID)).toHaveCount(3);
      await expect(page.getByTestId(NOTE_TESTID)).toHaveText([NOTE_TEXT]);
    }, { timeout: UI_READY });

    await test.step('no Gaps row repeats the missing hand-offs', async () => {
      await expect(page.getByText(TOOLS_ROW, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(GAPS_ROW, { exact: true })).toHaveCount(0);
      await expect(page.getByText(FLOW_GAP_TEXT, { exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });
  },
);
