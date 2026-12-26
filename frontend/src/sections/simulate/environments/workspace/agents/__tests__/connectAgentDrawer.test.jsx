import { describe, expect, it, onTestFinished, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render as renderPage } from "src/utils/test-utils";
import ConnectAgentDrawer from "../ConnectAgentDrawer";

const agents = vi.hoisted(() => ({ list: [] }));
// The server filters by type and searches; here it answers with the list.
const listAgents = vi.hoisted(() =>
  vi.fn(() => ({
    data: { items: agents.list, total: agents.list.length },
    isLoading: false,
  })),
);
vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgentsInfinite: listAgents,
}));
// The agent's production version is v1; its paged select has its own tests.
// agent-9 is an agent the workspace already has, saved again under another name.
vi.mock("src/api/agents/agentDetail", () => ({
  useAgentDetail: (id) => ({
    data: id === "agent-9" ? { name: "Returns desk" } : undefined,
  }),
  useAgentVersion: (id, versionId) => ({
    data: id && versionId ? { label: versionId.replace("ver-", "v") } : null,
  }),
}));
// "Use with my agent"'s version pick and fit check; their own tests cover them.
const fitOf = vi.hoisted(() => ({ fit: null, reading: false }));
vi.mock("../../../buildDrawer/starts/useAgentFit", () => ({
  useAdaptedVersion: (id) => ({ version: id ? { id: "ver-1" } : null }),
  useFit: ({ agentVersionId }) => ({
    fit: agentVersionId ? fitOf.fit : null,
    reading: Boolean(agentVersionId) && fitOf.reading,
    counted: true,
    retry: () => {},
  }),
}));
// Agent reading is off, as locally.
const reading = vi.hoisted(() => ({ on: false }));
vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => ({
    data: { readingEnabled: reading.on },
    isPending: false,
    isError: false,
  }),
}));
// Connecting answers with the adaptation job whose check and review follow in the drawer.
const connectInPlace = vi.hoisted(() => vi.fn());
const designOf = vi.hoisted(() => vi.fn());
const approve = vi.hoisted(() => vi.fn());
vi.mock("src/api/harness/releases", async () => {
  const { useMutation, useQuery } = await import("@tanstack/react-query");
  return {
    useConnectAgentInPlace: () => useMutation({ mutationFn: connectInPlace }),
    useHarnessAdaptationDesign: (id) =>
      useQuery({ queryKey: ["design", id], queryFn: () => designOf(id) }),
    approveHarnessAdaptation: approve,
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => "key-1",
  cancelHarnessJob: vi.fn(() => Promise.resolve()),
}));
// The Agents page's platform flow saves the agent; its own tests cover the form.
vi.mock("src/sections/agent-playground/connect/PlatformConnectFlow", () => ({
  default: ({ platform, agentType, onConnected }) => (
    <button
      type="button"
      onClick={() =>
        onConnected({
          id: "agent-9",
          name: "Returns line",
          modality: "text",
          source: null,
        })
      }
    >{`Connect on ${platform} as ${agentType}`}</button>
  ),
}));
vi.mock("src/sections/agent-playground/connect/GitHubConnectFlow", () => ({
  default: ({ outcome, returnTo }) => (
    <div>{`GitHub ${outcome}, back to ${returnTo}`}</div>
  ),
}));
// Sync beside the version has its own tests.
vi.mock("../SyncVersionButton", () => ({ default: () => null }));
vi.mock(
  "src/sections/agent-playground/connected/detail/AgentVersionSelect",
  () => ({ default: ({ value }) => <div>{`version ${value}`}</div> }),
);

const agent = (n) => ({
  id: `agent-${n}`,
  name: `Agent ${n}`,
  modality: "text",
  source: "github",
});

const env = { id: "env-1", name: "Refund desk", suiteId: "suite-1" };
const render = (ui) =>
  renderPage(
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );

describe("ConnectAgentDrawer", () => {
  it("searches long lists on the server, and connects the picked agent's production version in place from the drawer", async () => {
    agents.list = [1, 2, 3].map(agent);
    fitOf.fit = {
      total: 1,
      unmeasured: [],
      agent: { name: "Agent 2", version: "v1" },
      rows: [{ world: "lookup_booking", agent: "find_order", kind: "mapped" }],
      platform_actions: [],
      agent_tools: [{ name: "find_order" }],
    };
    connectInPlace
      .mockRejectedValueOnce({
        error: "adaptation_agent_unsupported",
        message:
          "the agent has no provider agent id; reconnect it on the Agents page",
      })
      .mockResolvedValueOnce({ job: { job_id: "adapt-1" } });
    const review = {
      state: "awaiting_approval",
      composition_id: null,
      scenarios: [{ key: "a", title: "a" }],
      fit: { rows: fitOf.fit.rows, unmeasured: [] },
      conflicts: { checked: true, conflicts: [] },
      world: { rules: [] },
      check: null,
    };
    designOf.mockResolvedValueOnce(review).mockResolvedValue({
      ...review,
      state: "ready",
      composition_id: "env-1",
    });
    approve.mockResolvedValue({});
    const onClose = vi.fn();
    const { unmount } = render(
      <ConnectAgentDrawer open env={env} onClose={onClose} />,
    );
    expect(screen.queryByPlaceholderText("Search")).toBeNull();
    const row = screen.getByRole("radio", { name: "Agent 2" });
    await userEvent.click(row);
    // Picking the same agent again keeps its version.
    await userEvent.click(row);
    const use = screen.getByRole("button", { name: "Use Agent 2 here" });
    await waitFor(() => expect(use).toBeEnabled());
    await userEvent.click(use);
    expect(
      await screen.findByText(
        "The agent has no provider agent id. Reconnect it on the Agents page.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(use);
    // The review opens in the drawer; Connect approves it and the drawer closes on the environment.
    expect(await screen.findByText("Ready to connect")).toBeInTheDocument();
    expect(
      screen.getByText("1 of 1 cases can be measured."),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Connect Agent 2" }),
    );
    expect(approve).toHaveBeenCalledWith("adapt-1");
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(connectInPlace.mock.lastCall[0]).toEqual(
      expect.objectContaining({
        environment_id: "env-1",
        agent_version_id: "ver-1",
        pairing: { lookup_booking: "find_order" },
        mode: "review",
      }),
    );
    fitOf.fit = null;
    unmount();

    agents.list = [1, 2, 3, 4, 5, 6, 7].map(agent);
    render(<ConnectAgentDrawer open env={env} onClose={vi.fn()} />);
    expect(listAgents).toHaveBeenLastCalledWith(
      expect.objectContaining({
        search: "",
        filters: { agent_type: ["text"] },
      }),
    );
    await userEvent.type(screen.getByPlaceholderText("Search"), "Agent 7");
    await waitFor(() =>
      expect(listAgents).toHaveBeenLastCalledWith(
        expect.objectContaining({ search: "Agent 7" }),
      ),
    );
  });

  it("keeps the search box, and the last answer, until a search settles", async () => {
    const user = userEvent.setup();
    agents.list = [1, 2, 3, 4, 5, 6, 7].map(agent);
    onTestFinished(() => listAgents.mockReset());
    listAgents.mockImplementation(({ search }) => {
      const items = agents.list.filter((a) => a.name.includes(search));
      return { data: { items, total: items.length }, isLoading: false };
    });
    render(<ConnectAgentDrawer open env={env} onClose={vi.fn()} />);
    const box = screen.getByRole("textbox", { name: "Search" });
    listAgents.mockClear();
    await user.type(box, "Zed");
    expect(screen.getByRole("radio", { name: "Agent 7" })).toBeInTheDocument();
    expect(
      await screen.findByText('No chat agent matches "Zed".'),
    ).toBeInTheDocument();
    expect(
      new Set(listAgents.mock.calls.map(([asked]) => asked.search)),
    ).toEqual(new Set(["Zed"]));

    await user.clear(box);
    expect(box).toBeInTheDocument();
    expect(
      await screen.findByRole("radio", { name: "Agent 7" }),
    ).toBeInTheDocument();
    expect(box).toHaveFocus();
  });

  it("opens Retell, a chat environment's only way, straight away and takes a new agent that fits straight to its review", async () => {
    agents.list = [];
    fitOf.fit = {
      total: 1,
      unmeasured: [],
      agent: { name: "Returns line", version: "v1" },
      rows: [{ world: "lookup_booking", agent: "find_order", kind: "mapped" }],
      platform_actions: [],
      agent_tools: [{ name: "find_order" }],
    };
    connectInPlace.mockResolvedValueOnce({ job: { job_id: "adapt-2" } });
    designOf.mockResolvedValue({
      state: "awaiting_approval",
      composition_id: null,
      scenarios: [{ key: "a", title: "a" }],
      fit: { rows: fitOf.fit.rows, unmeasured: [] },
      conflicts: { checked: true, conflicts: [] },
      world: { rules: [] },
      check: null,
    });
    render(<ConnectAgentDrawer open env={env} onClose={vi.fn()} />);
    await userEvent.click(
      screen.getByRole("button", { name: /Connect a new chat agent/ }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Connect on retell as text" }),
    );
    expect(await screen.findByText("Ready to connect")).toBeInTheDocument();
    expect(connectInPlace.mock.lastCall[0]).toEqual(
      expect.objectContaining({ agent_version_id: "ver-1" }),
    );
    // The card names the agent the server kept and the platform it came from.
    expect(screen.getByText("Returns desk")).toBeInTheDocument();
    expect(screen.getByText("Retell · Chat")).toBeInTheDocument();
    fitOf.fit = null;
  });

  it("offers a voice environment no LiveKit or phone number way to connect a new agent", async () => {
    agents.list = [];
    render(
      <ConnectAgentDrawer
        open
        env={{ ...env, agentType: "voice" }}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(
      screen.getByRole("button", { name: /Connect a new voice agent/ }),
    );
    // Search looks across every tab; "phone" names all three voice ways.
    await userEvent.type(
      await screen.findByPlaceholderText(/Search ways to connect/),
      "phone",
    );
    expect(await screen.findByText("Vapi")).toBeInTheDocument();
    expect(screen.queryByText("LiveKit project")).not.toBeInTheDocument();
    expect(screen.queryByText("Phone number")).not.toBeInTheDocument();
  });

  it("opens at GitHub when the install sends the browser back", async () => {
    agents.list = [];
    reading.on = true;
    window.history.pushState(
      {},
      "",
      "/env/1?tab=overview&connect=github&github=connected",
    );
    render(
      <ConnectAgentDrawer
        open
        env={env}
        resumeWay="github"
        onClose={vi.fn()}
      />,
    );
    expect(
      await screen.findByText(
        "GitHub connected, back to /env/1?tab=overview&connect=github",
      ),
    ).toBeInTheDocument();
    reading.on = false;
    window.history.pushState({}, "", "/");
  });

  it("checks the picked agent against the suite, and won't use one with no tools", async () => {
    agents.list = [
      agent(1),
      { ...agent(2), name: "Phone line", source: "phone" },
    ];
    fitOf.fit = {
      total: 4,
      unmeasured: [],
      agent: { name: "Agent 1", version: "v1" },
      rows: [{ world: "lookup_booking", agent: null, kind: "missing" }],
      platform_actions: [],
      agent_tools: [],
    };
    const client = new QueryClient();
    const ui = () => (
      <QueryClientProvider client={client}>
        <ConnectAgentDrawer open env={env} onClose={vi.fn()} />
      </QueryClientProvider>
    );
    const { rerender } = renderPage(ui());
    // A phone agent has no tools to pair, so it can't be picked.
    expect(screen.getByRole("radio", { name: "Phone line" })).toBeDisabled();
    await userEvent.click(screen.getByRole("radio", { name: "Agent 1" }));
    expect(
      await screen.findByText(/no tools of its own to pair with this world/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Use Agent 1 here" }),
    ).toBeDisabled();
    // A just-connected code agent is still being read: the drawer waits instead of refusing.
    fitOf.fit = null;
    fitOf.reading = true;
    rerender(ui());
    expect(
      await screen.findByText(
        "Reading Agent 1's code. This takes a few minutes.",
      ),
    ).toBeInTheDocument();
    fitOf.reading = false;
  });
});
