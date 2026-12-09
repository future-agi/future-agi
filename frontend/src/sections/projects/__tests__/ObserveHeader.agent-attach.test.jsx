import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import ObserveHeader from "../ObserveHeader";
import { AgentsAttachApiProvider } from "src/sections/omega/agents-attach/AgentsAttachApiContext";
import { createAgentsAttachClient } from "src/sections/omega/agents-attach/agentsAttachApi";
import {
  TRIAGE,
  createAgentsMock,
  sampleAgents,
} from "src/sections/omega/agents-attach/__tests__/fixtures/agentsMock";

// The Observe project header offers "Add to agent" (or names the agent that
// holds the project) only behind the same Omega switch as Deployments
// (VITE_OMEGA_CONSOLE). With the switch off it neither shows the action nor
// reads the agents list.
const h = vi.hoisted(() => ({
  observeId: "project-1",
  pathname: "/dashboard/observe/project-1/llm-tracing",
  projectName: "support-agent",
}));

const authState = vi.hoisted(() => ({
  role: "Owner",
  authenticated: true,
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useAuthContext: () => authState,
  useSafeAuthContext: () => authState,
}));

// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: h.observeId }),
  useLocation: () => ({ pathname: h.pathname }),
}));
vi.mock("src/routes/hooks/use-url-state", async (importOriginal) => ({
  ...(await importOriginal()),
  useUrlState: (_key, initial) => [initial, vi.fn()],
}));
vi.mock("src/hooks/use-local-storage", async (importOriginal) => ({
  ...(await importOriginal()),
  getStorage: () => false,
  setStorage: vi.fn(),
}));
vi.mock("src/api/project/project-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetProjectDetails: () => ({ data: null }),
}));
vi.mock("../LLMTracing/common", async (importOriginal) => ({
  ...(await importOriginal()),
  useProjectList: () => ({
    data: [{ id: h.observeId, name: h.projectName }],
    isLoading: false,
  }),
}));
// Icons render as named stubs, so no glyph needs registering and no
// "Missing offline icon" label joins a button's name.
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ icon }) => <span data-testid={icon} />,
}));
vi.mock("src/components/tooltip/CustomTooltip", async (importOriginal) => {
  const MockTooltip = ({ children }) => children;
  MockTooltip.propTypes = { children: PropTypes.node };
  return { ...(await importOriginal()), default: MockTooltip };
});
vi.mock("src/components/share-dialog", async (importOriginal) => ({
  ...(await importOriginal()),
  ShareDialog: () => null,
}));
vi.mock("src/sections/project/TagEditor", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <span data-testid="tag-editor" />,
}));
vi.mock("../../project-detail/ConfigureProject", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

let client;
let mock;

const renderHeader = (agents = sampleAgents()) => {
  mock = createAgentsMock({ agents });
  const api = createAgentsAttachClient({
    fetchImpl: mock.fetch,
    mintAssertion: async () => ({ token: "t" }),
  });
  return render(
    <QueryClientProvider client={client}>
      <AgentsAttachApiProvider api={api}>
        <ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />
      </AgentsAttachApiProvider>
    </QueryClientProvider>,
  );
};

// The control is lazy and reads over a mocked network: allow for a loaded host.
const LOADED = { timeout: 10000 };

// The header loads the agent control lazily; load it once up front so the
// first test does not spend its wait on transforming that chunk.
beforeAll(async () => {
  await import("src/sections/omega/agents-attach/AgentAttachAction");
  await import("src/sections/omega/agents-attach/agentsAttachApi");
});

beforeEach(() => {
  h.observeId = "project-1";
  h.pathname = "/dashboard/observe/project-1/llm-tracing";
  authState.role = "Owner";
  authState.authenticated = true;
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
});

afterEach(() => {
  client.clear();
  vi.unstubAllEnvs();
});

describe("Observe project header: agent action", () => {
  it("shows Add to agent when the Omega switch is on and no agent holds the project", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    renderHeader();
    expect(
      await screen.findByRole("button", { name: "Add to agent" }, LOADED),
    ).toBeInTheDocument();
    expect(mock.requests).toEqual([
      { method: "GET", path: "/workspace/agents" },
    ]);
  });

  it("names the agent and environment that hold the project, linking its record", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    const agents = sampleAgents();
    agents[2].environments[3].observeProjectId = "project-1";
    agents[2].environments[3].source = "observe";
    renderHeader(agents);
    expect(
      await screen.findByRole(
        "link",
        { name: "Agent: Ticket triage · prod" },
        LOADED,
      ),
    ).toHaveAttribute("href", `/dashboard/deployments/agents/hosted/${TRIAGE}`);
    expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
  });

  it("hides Add to agent for a member role", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    authState.role = "Member";
    renderHeader();
    await waitFor(
      () =>
        expect(mock.requests).toEqual([
          { method: "GET", path: "/workspace/agents" },
        ]),
      LOADED,
    );
    await waitFor(() => expect(client.isFetching()).toBe(0), LOADED);
    expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
  });

  it("shows no agent action and reads no agents with the Omega switch off", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    renderHeader();
    expect(screen.getByRole("switch")).toBeInTheDocument();
    // Give a mounted control time to load, read the list and render (the
    // switch-on cases above do all of that well inside this wait).
    await act(async () => {
      await import("src/sections/omega/agents-attach/AgentAttachAction");
      await new Promise((resolve) => setTimeout(resolve, 500));
    });
    expect(mock.requests).toEqual([]);
    expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
    expect(screen.queryByRole("link", { name: /^Agent:/ })).toBeNull();
  });
});
