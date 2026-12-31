import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import type { AgentFixRunApi } from "src/generated/api-contracts/api.schemas";
import type { AgentChoice } from "src/sections/simulate/epochs/NewEpochDrawer";

const AGENT_ID = "agent-1111";
const SUPPORT = {
  id: "env-support",
  name: "Support line",
  agent_type: "voice",
};
const BILLING = {
  id: "env-billing",
  name: "Billing line",
  agent_type: "chat",
};

const inEnv = (
  fix: AgentFixRunApi,
  env: typeof SUPPORT,
  id: string,
  extra: Partial<AgentFixRunApi> = {},
): AgentFixRunApi => ({
  ...fix,
  id,
  environment_id: env.id,
  environment: { ...fix.environment, name: env.name },
  ...extra,
});

const ready = FIX_RUN_FIXTURES.find(
  (f: AgentFixRunApi) => f.state === "ready",
) as AgentFixRunApi;

const ALL: AgentFixRunApi[] = [
  inEnv(ready, SUPPORT, "fix-s2", { limited_validation: true }),
  inEnv(ready, BILLING, "fix-b1"),
  inEnv(ready, SUPPORT, "fix-s1"),
];

let currentAgent: {
  id: string;
  name: string;
  agentType: string | null;
  inbound: boolean | null;
  source: string | null;
  environmentCount: number;
} | null;

vi.mock("../useAgentRoute", () => ({
  default: () => ({
    agentId: AGENT_ID,
    agent: currentAgent,
  }),
}));

let served: AgentFixRunApi[];
let menu: (typeof SUPPORT)[];
let loadError: Error | null;
let runsLoading = false;
const refetch = vi.fn();
const asked: {
  envId: string;
  agentDefinitionId: string;
  search: string;
  states: string[];
  enabled?: boolean;
}[] = [];

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useWorkspaceFixRuns: ({
    envId = "",
    agentDefinitionId = "",
    search = "",
    states = [],
    enabled,
  }: {
    envId?: string;
    agentDefinitionId?: string;
    search?: string;
    states?: string[];
    enabled?: boolean;
  }) => {
    asked.push({ envId, agentDefinitionId, search, states, enabled });
    const fixes = served.filter(
      (f) =>
        (!envId || f.environment_id === envId) &&
        (!search ||
          (f.environment?.name ?? "")
            .toLowerCase()
            .includes(search.toLowerCase())) &&
        (!states.length || states.includes(f.state)),
    );
    const environmentCounts: Record<string, number> = {};
    fixes.forEach((f) => {
      environmentCounts[f.environment_id] =
        (environmentCounts[f.environment_id] ?? 0) + 1;
    });
    return {
      fixes,
      count: fixes.length,
      environmentCounts,
      environments: menu,
      isLoading: runsLoading,
      error: loadError,
      refetch,
    };
  },
}));

const openedWith: { agent?: AgentChoice | null; backTo?: string }[] = [];
vi.mock(
  "src/sections/simulate/epochs/NewEpochDrawer",
  async (importOriginal) => {
    const actual =
      await importOriginal<
        typeof import("src/sections/simulate/epochs/NewEpochDrawer")
      >();
    return {
      ...actual,
      default: ({
        open,
        agent,
        backTo,
      }: {
        open: boolean;
        agent?: AgentChoice | null;
        backTo?: string;
      }) => {
        if (open) openedWith.push({ agent, backTo });
        return open ? (
          <div data-testid="mock-new-epoch-drawer">
            {`New epoch for ${agent?.name ?? "none"}`}
          </div>
        ) : null;
      },
    };
  },
);

// The test setup lets everyone run; here the role decides.
vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

const { default: AgentEpochsTab } = await import("../AgentEpochsTab");
const { emptyDescriptionFor, pickerReasonFor } = await import(
  "../agentEpochsHelpers"
);

function renderTab(
  url = `/dashboard/agents/connected/${AGENT_ID}/epochs`,
  role?: string,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={{ authenticated: true, role } as never}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route
              path="/dashboard/agents/connected/:agentId/epochs"
              element={children}
            />
          </Routes>
        </MemoryRouter>
      </AuthContext.Provider>
    </QueryClientProvider>
  );
  return render(<AgentEpochsTab />, { wrapper: Wrapper });
}

const rowIds = () =>
  screen
    .queryAllByTestId(/^epoch-fix-/)
    .map((row) => row.getAttribute("data-testid")?.replace("epoch-", ""));

describe("AgentEpochsTab", () => {
  beforeEach(() => {
    currentAgent = {
      id: AGENT_ID,
      name: "Refund Assistant",
      agentType: "voice",
      inbound: true,
      source: "github",
      environmentCount: 2,
    };
    served = ALL;
    menu = [SUPPORT, BILLING];
    loadError = null;
    runsLoading = false;
    refetch.mockReset();
    asked.length = 0;
    openedWith.length = 0;
  });

  it("queries by agentDefinitionId, groups by environment, and omits the Agent column", () => {
    renderTab();

    expect(asked.at(-1)).toMatchObject({
      agentDefinitionId: AGENT_ID,
      envId: "",
      search: "",
    });
    expect(screen.queryByRole("columnheader", { name: "Agent" })).toBeNull();
    expect(
      screen.getByRole("columnheader", { name: "Pull request" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId(`epoch-group-${SUPPORT.id}`)).toHaveTextContent(
      "Support line· 2 epochs",
    );
    expect(screen.getByTestId(`epoch-group-${BILLING.id}`)).toHaveTextContent(
      "Billing line· 1 epoch",
    );
    expect(rowIds()).toEqual(["fix-s2", "fix-s1", "fix-b1"]);
    // Limited validation stays surfaced from shared FixResult.
    expect(screen.getByText(/Limited validation/i)).toBeInTheDocument();
  });

  it("narrows by environment and switches to ungrouped listing", async () => {
    const user = userEvent.setup();
    renderTab();

    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    await user.click(
      await screen.findByRole("option", { name: "Billing line" }),
    );
    expect(asked.at(-1)?.envId).toBe(BILLING.id);
    expect(rowIds()).toEqual(["fix-b1"]);

    await user.click(screen.getByRole("combobox", { name: "Group by" }));
    await user.click(screen.getByRole("option", { name: "No grouping" }));
    expect(screen.queryByTestId(/^epoch-group-/)).toBeNull();
  });

  it.each(["workspace_viewer", "Viewer"])(
    "keeps New epoch off for %s, with the reason",
    (role) => {
      renderTab(undefined, role);
      expect(screen.getByTestId("agent-epochs-new-button")).toBeDisabled();
      expect(
        screen.getByLabelText("You don't have permission to start epochs."),
      ).toBeInTheDocument();
    },
  );

  it.each(["workspace_member", "Member"])(
    "opens New epoch for %s",
    async (role) => {
      const user = userEvent.setup();
      renderTab(undefined, role);
      await user.click(screen.getByTestId("agent-epochs-new-button"));
      expect(screen.getByTestId("mock-new-epoch-drawer")).toBeInTheDocument();
    },
  );

  it("opens NewEpochDrawer with the mapped preset agent and backTo path", async () => {
    const user = userEvent.setup();
    renderTab(`/dashboard/agents/connected/${AGENT_ID}/epochs?v=ver-2`);

    await user.click(screen.getByTestId("agent-epochs-new-button"));
    expect(screen.getByTestId("mock-new-epoch-drawer")).toHaveTextContent(
      "New epoch for Refund Assistant",
    );
    expect(openedWith.at(-1)).toEqual({
      agent: {
        id: AGENT_ID,
        name: "Refund Assistant",
        modality: "voice",
        direction: "inbound",
        source: "github",
        environmentCount: 2,
      },
      backTo: `/dashboard/agents/connected/${AGENT_ID}/epochs?v=ver-2`,
    });
  });

  it("shows editable empty state and opens NewEpochDrawer with preset agent", async () => {
    const user = userEvent.setup();
    served = [];
    menu = [];
    renderTab();

    expect(
      screen.getByText("No epochs for this agent yet"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Start one with New epoch, from Debug failures on a finished run, or with Run Epoch on an Error Feed issue.",
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByTestId("agent-epochs-new-button"));
    expect(screen.getByTestId("mock-new-epoch-drawer")).toBeInTheDocument();
  });

  it.each([
    ["github", /Start one with New epoch/],
    ["archive", /Start one with New epoch/],
    ["vapi", /runs on Vapi outside Future AGI/],
    ["retell", /runs on Retell outside Future AGI/],
    ["livekit", /runs on LiveKit outside Future AGI/],
    ["bland", /runs on Bland\.ai outside Future AGI/],
    ["phone", /reached by phone outside Future AGI/],
    ["mcp", /runs outside Future AGI/],
  ])("formats per-agent-type empty state copy for %s", (source, pattern) => {
    expect(emptyDescriptionFor({ source })).toMatch(pattern);
  });

  it.each([
    ["github", null],
    ["archive", null],
    [null, null],
    ["vapi", "Runs outside Future AGI, so an epoch can't change it yet"],
    ["phone", "Runs outside Future AGI, so an epoch can't change it yet"],
    ["mcp", "Runs outside Future AGI, so an epoch can't change it yet"],
  ])("gives the New epoch picker's reason for %s", (source, reason) => {
    expect(pickerReasonFor({ source })).toBe(reason);
  });

  it("renders hosted-agent empty state and still opens New epoch drawer", async () => {
    const user = userEvent.setup();
    currentAgent = {
      id: AGENT_ID,
      name: "Customer Support Line",
      agentType: "voice",
      inbound: true,
      source: "vapi",
      environmentCount: 1,
    };
    served = [];
    menu = [];
    renderTab();

    expect(
      screen.getByText("No epochs for this agent yet"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/This agent runs on Vapi outside Future AGI/),
    ).toBeInTheDocument();
    await user.click(screen.getByTestId("agent-epochs-new-button"));
    expect(screen.getByTestId("mock-new-epoch-drawer")).toHaveTextContent(
      "New epoch for Customer Support Line",
    );
  });

  it("renders error state and retries on demand", async () => {
    const user = userEvent.setup();
    served = [];
    loadError = new Error("boom");
    renderTab();

    expect(screen.getByText("Couldn't load epochs")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(refetch).toHaveBeenCalledTimes(1));
  });

  it("searches environments on the server", async () => {
    const user = userEvent.setup();
    renderTab();

    await user.type(
      screen.getByRole("textbox", { name: "Search by environment" }),
      "support",
    );
    await waitFor(() => expect(asked.at(-1)?.search).toBe("support"));
    expect(
      within(screen.getByTestId(`epoch-group-${SUPPORT.id}`)).getByText(
        "Support line",
      ),
    ).toBeInTheDocument();
    expect(rowIds()).toEqual(["fix-s2", "fix-s1"]);
  });

  it("shows empty state instead of 6 skeleton rows when the agent has 0 environments", () => {
    currentAgent = {
      id: AGENT_ID,
      name: "Unread Agent",
      agentType: "voice",
      inbound: true,
      source: "github",
      environmentCount: 0,
    };
    served = [];
    menu = [];
    runsLoading = true;
    const { container } = renderTab();

    expect(asked.at(-1)?.enabled).toBe(false);
    expect(
      screen.getByText("No epochs for this agent yet"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(container.querySelectorAll(".MuiSkeleton-root")).toHaveLength(0);
  });

  it("locks New epoch with ViewerLock for Viewers in both list and empty states", async () => {
    const user = userEvent.setup();
    const { unmount } = renderTab(undefined, "Viewer");

    const listBtn = screen.getByTestId("agent-epochs-new-button");
    expect(listBtn).toBeDisabled();
    await user.hover(listBtn.parentElement!);
    expect(
      await screen.findByText("You don't have permission to start epochs."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mock-new-epoch-drawer")).toBeNull();
    unmount();

    served = [];
    menu = [];
    renderTab(undefined, "Viewer");
    const emptyBtn = screen.getByTestId("agent-epochs-new-button");
    expect(emptyBtn).toBeDisabled();
    expect(screen.queryByTestId("mock-new-epoch-drawer")).toBeNull();
  });
});
