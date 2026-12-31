import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// When agent reading is off (Standalone leaves HARNESS_AGENT_READING_ENABLED unset),
// useConnectAgentPath() routes Agents › New agent › Connect agents to Build environment
// (?tab=build) instead of /dashboard/agents/connect, the page this flow drives.
test.skip(
  process.env.E2E_STACK === 'standalone',
  'Agents › Connect routes to /dashboard/agents/connect only when agent reading is enabled on the distributed stack',
);

// frontend/src/utils/axios.js agentDefinitions.create, posted by PlatformConnectFlow.jsx.
const CREATE_PATH = '/simulate/agent-definitions/create/';
// frontend/src/sections/agent-playground/useConnectAgentPath.js: Connect agents opens Build
// environment until this request has answered that agent reading is on.
const CONNECT_AVAILABILITY_PATH = '/simulate/agents/connect/availability/';
// frontend/src/utils/axios.js endpoints.agentDefinitions.detail (AgentDefinitionDetailView).
const AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
// frontend/src/sections/simulate/environments/buildDrawer/buildDrawerCatalog.js TABS and the
// chat_endpoint row; ConnectSection.jsx WayRow names each row button "Connect <name>".
const OTHER_WAYS_TAB = /^Other ways\b/;
const CHAT_ENDPOINT_ROW = 'Connect Chat endpoint';
// frontend/src/sections/agent-playground/connect/ChatTransportFields.jsx: the transport picker
// (SegmentedTabs aria-label "Chat transport", tab labels from chatTransport.js CHAT_TRANSPORTS)
// and the WebSocket mapping fields' aria-labels.
const TRANSPORT_PICKER = 'Chat transport';
const WEBSOCKET_TAB = 'WebSocket';
const REQUEST_LABEL = 'Request message (optional)';
const TEXT_PATH_LABEL = 'Reply text path';
const END_PATH_LABEL = 'End path (optional)';
const END_VALUE_LABEL = 'End value';
const SESSION_PATH_LABEL = 'Session id path (optional)';
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx: the chat_endpoint
// field aria-labels and its submit button. The model field is shown for HTTP only.
const NAME_LABEL = 'Agent name';
const ENDPOINT_URL_LABEL = 'Endpoint URL';
const MODEL_LABEL = 'Model name (optional)';
const API_KEY_LABEL = 'API key (optional)';
const PROMPT_LABEL = 'System prompt';
const CONNECT_BUTTON = 'Connect agent';
// futureagi/simulate/views/agent_definition.py _connected_kind and connected_payload in
// futureagi/simulate/services/agent_versions.py: a chat endpoint is saved as connector http in
// connect_only mode, with the checked chat_transport (connected_agent_config.chat_transport_config)
// in its config beside the url. Connect makes no call to the endpoint, so a made-up URL connects.
const CONNECTOR = 'http';
const MODE = 'connect_only';
const TRANSPORT = 'websocket';
// futureagi/simulate/services/agent_definition.py ENDPOINT_KEY_ENV_NAMES: the name a build carries the
// saved endpoint key under. The value stays in the version's encrypted credential set.
const ENDPOINT_KEY_NAME = 'ALK_RUNNER_TARGET_API_KEY';
// futureagi/simulate/models/hosted_harness.py HostedHarnessJob.State, an ended build. A key that may
// not go to the endpoint ends the build with failure code endpoint_key_refused and no attempt.
const JOB_ENDED = ['failed', 'canceled'];
// frontend/src/sections/agent-playground/connected/detail/BuildEnvironmentButton.jsx and
// BuildEnvironmentDialog.jsx: the button, the dialog title, its Name field and its submit
// (named "Build anyway" when the preflight only warns).
const BUILD_BUTTON = 'Build environment';
const BUILD_DIALOG = (agentName: string) => `Build an environment for ${agentName}`;
const BUILD_SUBMIT = /^(Build environment|Build anyway)$/;
// frontend/src/routes/paths.js simulate.environments.detail, where BuildEnvironmentDialog
// navigates after the create.
const ENVIRONMENT_URL = /\/dashboard\/simulate\/environments\/([0-9a-f-]{36})$/;
// frontend/src/sections/agent-playground/connected/detail/definitionRows.js sourceRows and
// connect/chatTransport.js CHAT_TRANSPORTS: a chat endpoint's Transport row, label then value.
const DEFINITION_TRANSPORT = { label: 'Transport', value: 'WebSocket' };
// AgentConnectionsTab.tsx: the same transport and the masked key on the Connections tab.
const CONNECTIONS_TRANSPORT = 'connections-transport-row';
const CONNECTIONS_KEY = 'connections-endpoint-key-row';
// frontend/src/sections/simulate/environments/workspace/overview/overview.constants.js (facts and
// CONNECTOR_LABEL) and _fixtures/surfaces.js: the environment's Channel and Connector facts.
const CHANNEL_FACT = { label: 'Channel', value: 'Chat' };
const CONNECTOR_FACT = { label: 'Connector', value: 'Chat endpoint' };
const UI_READY = 60_000;

// futureagi/simulate/views/agent_definition.py CreateAgentDefinitionView: the 201 body.
interface CreatedAgent {
  agent: { id: string };
}

interface AgentDetail {
  id: string;
  websocket_url: string | null;
}

interface StoredConnection {
  connector: string | null;
  mode: string | null;
  url: string | null;
  transport: string | null;
  request_template: unknown;
  frames: unknown;
  session_path: string | null;
  response_path: string | null;
}

interface RuntimeRow extends StoredConnection {
  agent_version_id: string;
}

interface JobRow extends StoredConnection {
  id: string;
  agent_version_id: string;
  names_key: boolean;
  holds_key: boolean;
}

interface LaunchRow {
  state: string;
  code: string | null;
  attempts: number;
}

// The connection columns read from a runtime's agent_payload or a job's payload->'agent'.
const CONNECTION_COLUMNS = (agent: string) => `
  ${agent}->>'connector' AS connector,
  ${agent}->>'mode' AS mode,
  ${agent}->'config'->>'url' AS url,
  ${agent}->'config'->>'transport' AS transport,
  ${agent}->'config'->'request_template' AS request_template,
  ${agent}->'config'->'frames' AS frames,
  ${agent}->'config'->>'session_path' AS session_path,
  ${agent}->'config'->>'response_path' AS response_path`;

// What this flow covers is storage and the launch of the build: the endpoint URL is made up, so it
// never opens a socket, never runs Check connection and never streams SSE. The build's sandbox is
// mock-daytona, which runs no harness, so the build stops after its launch and never finishes. The
// transports themselves (the two-turn check over HTTP, SSE and WebSocket against live echo agents,
// its deadline and size cap) are covered by futureagi/simulate/tests/test_chat_endpoint_transports.py.
test(
  'SIM-E2E-128: a WebSocket chat agent connected with an API key and its own frames has its transport and mapping stored, and a build of it carries that stored config and is launched with the key (no socket is opened)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-128',
      area: 'simulate',
      userGoal:
        'A developer connects a chat agent that needs an API key and talks over a secure WebSocket in its own message format, and the agent is saved with that transport and frame mapping; the environment built from it carries that config, and its build is launched instead of being refused for sending the key to a wss:// endpoint; the flow never reaches the agent',
      steps: [
        'sign in through /auth/jwt/login',
        'open Agents from the sidebar and click New agent › Connect agents',
        'open the Other ways tab and click Chat endpoint',
        'pick WebSocket as how the agent talks, and see the Model name field go away',
        'fill the agent name, a wss:// endpoint URL, the API key, the request message, the reply text path, the end path and value, the session id path and the system prompt, and press Connect agent',
        'land on the new agent, see the WebSocket transport on Definition and Connections with the key masked, and go back to Overview',
        'click Build environment',
        'type the environment name and submit, and land on the new environment, named as a chat endpoint',
      ],
      backendChecks: [
        'the create request answers 201',
        "exactly one PG simulate_harness_agent_version_runtime row for the agent's versions, with connector http, mode connect_only, the typed wss:// URL, transport websocket and the typed request template, frame rules and session path in its config",
        'GET /simulate/agent-definitions/{id}/ returns the typed wss:// URL',
        "the environment's PG simulate_hosted_harness_job row builds that version, and its payload agent carries connector http, the wss:// URL, transport websocket and the same request template, frame rules and session path; it names the endpoint key and does not hold its value",
        'the build has a PG simulate_hosted_harness_attempt row, which is written only once the key has passed its endpoint check',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Nine 60 s UI steps, two waits on the version's check, one on the launch, and two storage reads.
    test.setTimeout(10 * UI_READY + 3 * POLL.ASYNC_JOB.timeout);
    const minted = `e2e-sim128-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = minted;
    const environmentName = `${minted}-env`;
    const endpointUrl = `wss://e2e-ws-agent.example.com/${minted}/chat`;
    const apiKey = `${minted}-endpoint-key`;
    const prompt = `You answer billing questions for ${minted}.`;
    // The agent's own frame format: the minted value anchors the stored template.
    const requestTemplate = {
      kind: 'user_turn',
      agent: minted,
      text: '{{new_message_content}}',
      conversation: '{{thread_id}}',
      session: '{{session_id}}',
    };
    const textPath = 'data.delta';
    const endPath = 'data.type';
    const endValue = `${minted}-done`;
    const sessionPath = 'data.session_id';
    // chatTransport.js buildChatTransport turns the mapping into these frame rules, and
    // connected_agent_config._stream_rules keeps them as given.
    const expected: StoredConnection = {
      connector: CONNECTOR,
      mode: MODE,
      url: endpointUrl,
      transport: TRANSPORT,
      request_template: requestTemplate,
      frames: {
        completion: { path: endPath, values: [endValue] },
        text: [{ mode: 'delta', path: textPath }],
      },
      session_path: sessionPath,
      response_path: null,
    };
    await testInfo.attach('minted', {
      contentType: 'application/json',
      body: JSON.stringify({ agentName, environmentName, endpointUrl, expected, organizationId: actor.organizationId }),
    });

    await test.step('sign in through the login page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open Agents › New agent › Connect agents', async () => {
      const availability = page.waitForResponse(
        (response) => response.request().method() === 'GET' && response.url().includes(CONNECT_AVAILABILITY_PATH),
        { timeout: UI_READY },
      );
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected$/, { timeout: UI_READY });
      expect((await availability).status()).toBe(200);
      await page.getByRole('button', { name: 'New agent', exact: true }).click();
      await page.getByRole('menuitem', { name: /Connect agents/i }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect$/, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('Other ways › Chat endpoint opens its drawer', async () => {
      await page.getByRole('tab', { name: OTHER_WAYS_TAB }).click();
      const chatRow = page.getByRole('button', { name: CHAT_ENDPOINT_ROW, exact: true });
      await expect(chatRow).toBeEnabled({ timeout: UI_READY });
      await chatRow.click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect\?source=chat_endpoint$/, { timeout: UI_READY });
      await expect(page.getByRole('textbox', { name: ENDPOINT_URL_LABEL, exact: true }))
        .toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('pick WebSocket: the model field goes and the frame mapping appears', async () => {
      const picker = page.getByRole('tablist', { name: TRANSPORT_PICKER, exact: true });
      await expect(page.getByLabel(MODEL_LABEL, { exact: true })).toBeVisible({ timeout: UI_READY });
      await picker.getByRole('tab', { name: WEBSOCKET_TAB, exact: true }).click();
      await expect(picker.getByRole('tab', { name: WEBSOCKET_TAB, exact: true }))
        .toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(page.getByLabel(MODEL_LABEL, { exact: true })).toHaveCount(0);
      await expect(page.getByLabel(REQUEST_LABEL, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const connect = page.getByRole('button', { name: CONNECT_BUTTON, exact: true });
    await test.step('fill the endpoint and its frame mapping', async () => {
      await page.getByLabel(NAME_LABEL, { exact: true }).fill(agentName);
      await page.getByLabel(ENDPOINT_URL_LABEL, { exact: true }).fill(endpointUrl);
      await page.getByLabel(API_KEY_LABEL, { exact: true }).fill(apiKey);
      await page.getByLabel(REQUEST_LABEL, { exact: true }).fill(JSON.stringify(requestTemplate));
      // The reply fields appear once the agent has its own request message.
      await page.getByLabel(TEXT_PATH_LABEL, { exact: true }).fill(textPath);
      await page.getByLabel(END_PATH_LABEL, { exact: true }).fill(endPath);
      await page.getByLabel(END_VALUE_LABEL, { exact: true }).fill(endValue);
      await page.getByLabel(SESSION_PATH_LABEL, { exact: true }).fill(sessionPath);
      await page.getByLabel(PROMPT_LABEL, { exact: true }).fill(prompt);
      await expect(connect).toBeEnabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    let agentId = '';
    await test.step('connect saves the agent and opens it', async () => {
      const created = page.waitForResponse(
        (r) => r.url().endsWith(CREATE_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await connect.click();
      const response = await created;
      const body = await response.text();
      await testInfo.attach('create-response', { contentType: 'application/json', body });
      expect(response.status(), body).toBe(201);
      agentId = (JSON.parse(body) as CreatedAgent).agent.id;
      await testInfo.attach('agent', { contentType: 'application/json', body: JSON.stringify({ agentId }) });
      await expect(page).toHaveURL(new RegExp(`/dashboard/agents/connected/${agentId}/overview$`), { timeout: UI_READY });
      await expect(page.getByText(agentName, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const versionId = await test.step('storage: the version stores the WebSocket transport and its mapping', async () => {
      const runtimes = await probe.pg<RuntimeRow>(
        `SELECT r.agent_version_id::text AS agent_version_id, ${CONNECTION_COLUMNS('r.agent_payload')}
           FROM simulate_harness_agent_version_runtime r
           JOIN simulate_agent_version v ON v.id = r.agent_version_id
          WHERE v.agent_definition_id = $1`,
        [agentId]);
      await testInfo.attach('runtimes', { contentType: 'application/json', body: JSON.stringify(runtimes, null, 2) });
      expect(runtimes.map(({ agent_version_id: _id, ...stored }) => stored)).toEqual([expected]);
      return runtimes[0].agent_version_id;
    });

    await test.step('api: the agent answers with the wss:// endpoint', async () => {
      const agent = await actor.api.get<AgentDetail>(AGENT(agentId));
      await testInfo.attach('agent-detail', { contentType: 'application/json', body: JSON.stringify(agent, null, 2) });
      expect({ id: agent.id, websocket_url: agent.websocket_url }).toEqual({ id: agentId, websocket_url: endpointUrl });
    });

    const labelled = ({ label, value }: { label: string; value: string }) =>
      page.getByText(label, { exact: true }).locator('..').filter({ hasText: new RegExp(`^${label}${value}$`) });
    await test.step('ui: Definition and Connections name the transport, and the key stays masked', async () => {
      await page.getByRole('tab', { name: 'Definition', exact: true }).click();
      await expect(labelled(DEFINITION_TRANSPORT)).toBeVisible({ timeout: UI_READY });
      await page.getByRole('tab', { name: 'Connections', exact: true }).click();
      await expect(page.getByTestId(CONNECTIONS_TRANSPORT)).toContainText(DEFINITION_TRANSPORT.value, { timeout: UI_READY });
      await expect(page.getByTestId(CONNECTIONS_KEY)).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId(CONNECTIONS_KEY)).not.toContainText('Not saved');
      await expect(page.getByTestId(CONNECTIONS_KEY)).not.toContainText(apiKey);
      await page.getByRole('tab', { name: 'Overview', exact: true }).click();
      await expect(page).toHaveURL(new RegExp(`/dashboard/agents/connected/${agentId}/overview$`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    const jobId = await test.step('ui: Build environment from the agent lands on the new environment', async () => {
      // The button and the submit wait for the version's check to finish.
      const open = page.getByRole('button', { name: BUILD_BUTTON, exact: true }).first();
      await expect(open).toBeEnabled({ timeout: POLL.ASYNC_JOB.timeout });
      await open.click();
      const dialog = page.getByRole('dialog', { name: BUILD_DIALOG(agentName) });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      await dialog.getByLabel('Name').fill(environmentName);
      const submit = dialog.getByRole('button', { name: BUILD_SUBMIT });
      await expect(submit).toBeEnabled({ timeout: POLL.ASYNC_JOB.timeout });
      await submit.click();
      await expect(page).toHaveURL(ENVIRONMENT_URL, { timeout: UI_READY });
      const id = ENVIRONMENT_URL.exec(new URL(page.url()).pathname)?.[1] ?? '';
      await testInfo.attach('job-id', { contentType: 'text/plain', body: id });
      return id;
    }, { timeout: UI_READY * 2 + POLL.ASYNC_JOB.timeout * 2 });

    await test.step('ui: the environment names its channel and connector', async () => {
      await expect(labelled(CONNECTOR_FACT)).toBeVisible({ timeout: UI_READY });
      await expect(labelled(CHANNEL_FACT)).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('storage: the build carries the version and its WebSocket transport', async () => {
      const jobs = await probe.pg<JobRow>(
        `SELECT id::text, agent_version_id::text, ${CONNECTION_COLUMNS("payload->'agent'")},
                jsonb_exists(payload->'agent'->'secret_refs', $3) AS names_key,
                position($4 in payload::text) > 0 AS holds_key
           FROM simulate_hosted_harness_job
          WHERE organization_id = $1::uuid AND payload->'metadata'->>'name' = $2`,
        [actor.organizationId, environmentName, ENDPOINT_KEY_NAME, apiKey]);
      await testInfo.attach('job', { contentType: 'application/json', body: JSON.stringify(jobs, null, 2) });
      expect(jobs).toEqual([
        { id: jobId, agent_version_id: versionId, ...expected, names_key: true, holds_key: false },
      ]);
    });

    await test.step('storage: the build is launched, its key accepted for the wss:// endpoint', async () => {
      const readLaunch = async (): Promise<LaunchRow> => {
        const [row] = await probe.pg<LaunchRow>(
          `SELECT j.state, j.failure->>'code' AS code,
                  (SELECT count(*)::int FROM simulate_hosted_harness_attempt a WHERE a.job_id = j.id) AS attempts
             FROM simulate_hosted_harness_job j WHERE j.id = $1`,
          [jobId]);
        return row;
      };
      let launch = await readLaunch();
      await expect.poll(async () => {
        launch = await readLaunch();
        return launch.attempts > 0 || JOB_ENDED.includes(launch.state);
      }, POLL.ASYNC_JOB).toBe(true);
      await testInfo.attach('launch', { contentType: 'application/json', body: JSON.stringify(launch) });
      expect(launch.attempts, `the build ended as ${launch.state} (${launch.code}) before its launch`).toBeGreaterThan(0);
    });
  },
);
