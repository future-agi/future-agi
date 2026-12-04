import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { readyEnvironmentFrom } from "../readyEnvironments";
import ReadyEnvironmentPanel from "../starts/ReadyEnvironmentPanel";

const { fit } = vi.hoisted(() => ({ fit: vi.fn(() => ({})) }));
vi.mock("src/api/harness/releases", () => ({ useHarnessReleaseFit: fit }));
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
const mount = (channel = "chat", initialTab = "start") =>
  render(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel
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
  vi.spyOn(axios, "post").mockReturnValue(
    new Promise((done) => {
      resolve = done;
    }),
  );
  mount();
  await openRetell();
  fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Back" })).toBeDisabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.getByRole("textbox", { name: "Agent name" })).toBeVisible();
  await act(async () => resolve({ data: { agent: { id: "persisted" } } }));
  expect(
    await screen.findByRole("radio", { name: "New agent" }),
  ).toHaveAttribute("aria-checked", "true");
});
it("does not select an incompatible saved agent", async () => {
  saved.agent_type = "voice";
  vi.spyOn(axios, "post").mockResolvedValue({
    data: { agent: { id: saved.id } },
  });
  mount();
  await openRetell();
  fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
  expect(
    await screen.findByText(/this world requires a chat agent/),
  ).toBeVisible();
  expect(screen.queryByRole("radio", { name: "New agent" })).toBeNull();
  expect(fit).toHaveBeenLastCalledWith({
    suiteId: "selected-suite",
    agentVersionId: null,
    pairing: null,
  });
});

it("installs the GitHub App in its own window, staying on the same world", async () => {
  const popup = { location: {}, closed: false, close: vi.fn() };
  const open = vi.spyOn(window, "open").mockReturnValue(popup);
  const post = vi.spyOn(axios, "post").mockResolvedValue({
    data: { result: { install_url: "https://github.com/apps/x/new" } },
  });
  window.history.replaceState({}, "", `${route}&connectReady=github`);
  mount("chat", "world");
  fireEvent.click(
    await screen.findByRole("button", { name: "Install GitHub App" }),
  );
  expect(open).toHaveBeenCalledTimes(1);
  await waitFor(() =>
    expect(popup.location.href).toBe("https://github.com/apps/x/new"),
  );
  expect(post).toHaveBeenCalledWith(endpoints.integrations.github.install, {});
  expect(window.location.pathname + window.location.search).toBe(
    `${route}&connectReady=github`,
  );
  expect(screen.getByText(/Finish in the GitHub window/)).toBeVisible();
  open.mockRestore();
});
