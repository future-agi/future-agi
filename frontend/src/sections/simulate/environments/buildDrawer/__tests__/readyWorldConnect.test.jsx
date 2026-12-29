import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { readyEnvironmentFrom } from "../readyEnvironments";
import ReadyEnvironmentPanel from "../starts/ReadyEnvironmentPanel";
import ConnectSection from "../ConnectSection";
import useConnectWays, {
  READING_OFF_NOTE,
  READING_OFF_OPERATOR_HINT,
} from "../useConnectWays";

const { fit } = vi.hoisted(() => ({ fit: vi.fn(() => ({})) }));
vi.mock("src/api/harness/releases", () => ({ useHarnessReleaseFit: fit }));
// The GitHub install runs in its own window; the page itself never navigates.
const installWindow = vi.hoisted(() => ({
  status: "idle",
  error: null,
  open: vi.fn(),
  focus: vi.fn(),
  dismiss: vi.fn(),
}));
vi.mock(
  "src/sections/settings/integrations/useGitHubInstallWindow",
  async (original) => ({
    ...(await original()),
    default: () => installWindow,
  }),
);
vi.mock("src/auth/hooks", async (original) => ({
  ...(await original()),
  useAuthContext: () => ({ role: "Member" }),
}));
vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: ({ selectedAgentId }) => ({
    data: {
      pages: [
        {
          results: selectedAgentId
            ? [{ id: `${selectedAgentId}-version`, is_active: true }]
            : [],
        },
      ],
    },
  }),
}));
let client;
let saved;
const route =
  "/dashboard/simulate/environments?build=world%3Arelease%3Astart&keep=yes";
beforeEach(() => {
  window.history.replaceState({}, "", route);
  saved = {
    id: "persisted",
    agent_name: "New agent",
    agent_type: "text",
    source: "retell_chat",
  };
  vi.spyOn(axios, "get").mockImplementation(async (url) => {
    if (url === endpoints.agentDefinitions.list)
      return {
        data: {
          results: [
            { id: "existing", agent_name: "Existing chat", agent_type: "text" },
          ],
          count: 1,
        },
      };
    if (url === endpoints.agentDefinitions.connectAvailability)
      return { data: { reading_enabled: true } };
    if (url === endpoints.agentDefinitions.detail("persisted"))
      return { data: saved };
    if (url === endpoints.integrations.connections.list)
      return { data: { result: { connections: [] } } };
    throw new Error(`Unexpected request: ${url}`);
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  client.clear();
  vi.mocked(axios.get).mockRestore();
  if (vi.isMockFunction(axios.post)) axios.post.mockRestore();
});
const mount = (channel = "chat", initialTab = "start", onBusyChange) =>
  render(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel
        onBusyChange={onBusyChange}
        item={{
          initialTab,
          world: readyEnvironmentFrom({
            id: "release",
            name: "synthetic",
            tools: [],
            catalogue: { channel },
            suites: [
              {
                id: "selected-suite",
                name: "synthetic_base",
                scenario_count: 2,
              },
            ],
          }),
        }}
      />
    </QueryClientProvider>,
  );
const openRetell = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Connect a new agent" }));
  fireEvent.click(await screen.findByRole("tab", { name: /platform/i }));
  fireEvent.click(screen.getByRole("button", { name: "Connect Retell AI" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Agent name" }), {
    target: { value: "New agent" },
  });
  fireEvent.change(
    screen.getByRole("textbox", { name: /^(Chat agent ID|Agent ID)$/ }),
    { target: { value: "agent_test" } },
  );
  fireEvent.change(screen.getByLabelText("Retell API key"), {
    target: { value: "synthetic-key" },
  });
};
it("cancels inline connection without losing the world or selected agent", async () => {
  mount();
  fireEvent.click(await screen.findByRole("radio", { name: "Existing chat" }));
  await openRetell();
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(
    await screen.findByRole("radio", { name: "Existing chat" }),
  ).toHaveAttribute("aria-checked", "true");
  expect(window.location.pathname + window.location.search).toBe(route);
});
it.each([
  ["chat", "text"],
  ["voice", "voice"],
])(
  "saves a %s agent and selects it even outside the first list page",
  async (channel, modality) => {
    saved.agent_type = modality;
    const post = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { agent: { id: saved.id } } });
    mount(channel);
    await openRetell();
    fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
    expect(
      await screen.findByRole("radio", { name: "New agent" }),
    ).toHaveAttribute("aria-checked", "true");
    expect(post).toHaveBeenCalledWith(
      endpoints.agentDefinitions.create,
      expect.objectContaining({ agent_type: modality, provider: "retell" }),
    );
    expect(fit).toHaveBeenLastCalledWith({
      suiteId: "selected-suite",
      agentVersionId: "persisted-version",
      pairing: null,
    });
    expect(window.location.pathname + window.location.search).toBe(route);
  },
);
it("keeps a failed save open for correction", async () => {
  vi.spyOn(axios, "post").mockRejectedValue({
    code: "provider_key_rejected",
    message: "Check this API key",
  });
  mount();
  await openRetell();
  fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
  expect(await screen.findByText("Check this API key")).toBeVisible();
  expect(screen.getByLabelText("Retell API key")).toHaveValue("synthetic-key");
  expect(new URLSearchParams(window.location.search).get("connectReady")).toBe(
    "retell",
  );
});
it("restores the connection panel after returning to a world URL", async () => {
  window.history.replaceState({}, "", `${route}&connectReady=retell`);
  mount("chat", "world");
  expect(
    await screen.findByRole("textbox", { name: "Agent name" }),
  ).toBeVisible();
  expect(screen.queryByText("Simulation mode")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  fireEvent.click(await screen.findByRole("tab", { name: /platform/i }));
  expect(screen.queryByRole("button", { name: "Connect Vapi" })).toBeNull();
  expect(
    screen.getByRole("button", { name: "Connect Retell AI" }),
  ).toBeVisible();
});

it("keeps the sidebar open while saving", async () => {
  let resolve;
  const onBusyChange = vi.fn();
  vi.spyOn(axios, "post").mockReturnValue(
    new Promise((done) => {
      resolve = done;
    }),
  );
  mount("chat", "start", onBusyChange);
  await openRetell();
  fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Back" })).toBeDisabled(),
  );
  expect(onBusyChange).toHaveBeenCalledWith(true);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.getByRole("textbox", { name: "Agent name" })).toBeVisible();
  await act(async () => resolve({ data: { agent: { id: "persisted" } } }));
  expect(
    await screen.findByRole("radio", { name: "New agent" }),
  ).toHaveAttribute("aria-checked", "true");
  expect(onBusyChange).toHaveBeenLastCalledWith(false);
});
it("does not select an incompatible saved agent", async () => {
  saved.agent_type = "voice";
  vi.spyOn(axios, "post").mockResolvedValue({
    data: { agent: { id: saved.id } },
  });
  mount();
  await openRetell();
  fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
  await waitFor(() =>
    expect(
      screen.getByText(/this world requires a chat agent/),
    ).toBeVisible(),
  );
  expect(screen.queryByRole("radio", { name: "New agent" })).toBeNull();
  expect(fit).toHaveBeenLastCalledWith({
    suiteId: "selected-suite",
    agentVersionId: null,
    pairing: null,
  });
});

it("installs GitHub in its own window and keeps the same world open", async () => {
  window.history.replaceState(
    {},
    "",
    `${route}&connectReady=github&github=cancelled`,
  );
  installWindow.open.mockClear();
  mount("chat", "world");
  fireEvent.click(
    await screen.findByRole("button", { name: "Install GitHub App" }),
  );
  expect(installWindow.open).toHaveBeenCalledTimes(1);
  // No redirect away and back: the drawer stays on this world's connect step.
  expect(window.location.pathname).toBe("/dashboard/simulate/environments");
  const params = new URLSearchParams(window.location.search);
  expect(params.get("build")).toBe("world:release:start");
  expect(params.get("keep")).toBe("yes");
  expect(params.get("connectReady")).toBe("github");
  expect(params.get("return_to")).toBeNull();
});

// The pickers fed by useConnectWays (build drawer, inline catalog, workspace
// connect drawer) show the operator hint under the reason.
function WaysPicker() {
  const ways = useConnectWays();
  return (
    <ConnectSection
      head={false}
      onPick={vi.fn()}
      items={ways.items}
      availabilityNote={ways.note}
      availabilityHint={ways.operatorHint}
    />
  );
}
const mountPicker = () =>
  render(
    <QueryClientProvider client={client}>
      <WaysPicker />
    </QueryClientProvider>,
  );

it("explains why code connections are off and how an operator turns them on", async () => {
  const get = axios.get.getMockImplementation();
  vi.mocked(axios.get).mockImplementation(async (url) =>
    url === endpoints.agentDefinitions.connectAvailability
      ? { data: { reading_enabled: false } }
      : get(url),
  );
  mountPicker();
  expect(await screen.findByText(READING_OFF_NOTE)).toBeVisible();
  expect(screen.getByText(READING_OFF_OPERATOR_HINT)).toBeVisible();
  expect(READING_OFF_OPERATOR_HINT).toMatch(
    /HARNESS_AGENT_READING_ENABLED=true/,
  );
});

it("shows no operator hint while code connections are on", async () => {
  mountPicker();
  expect(
    await screen.findByRole("button", { name: "Connect GitHub" }),
  ).toBeVisible();
  expect(screen.queryByText(READING_OFF_NOTE)).toBeNull();
  expect(screen.queryByText(READING_OFF_OPERATOR_HINT)).toBeNull();
});

it("offers Chat endpoint inside a Ready Chat environment for self-hosted workspaces", async () => {
  window.history.replaceState({}, "", `${route}&connectReady=new`);
  mount("chat", "world");
  fireEvent.click(await screen.findByRole("tab", { name: /Other ways/i }));
  expect(
    screen.getByRole("button", { name: "Connect Chat endpoint" }),
  ).toBeVisible();
});
