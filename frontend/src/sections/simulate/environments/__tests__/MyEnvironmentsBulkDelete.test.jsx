import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { render } from "src/utils/test-utils";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({ data: { items: [], total: 0 } }),
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
  deleteHarnessEnvironment: vi.fn(),
}));

const { listHarnessEnvironments, deleteHarnessEnvironment } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);
const { harnessEnvironmentKey } = await import(
  "src/api/simulate-environments/environment"
);
const { harnessJobKeys } = await import(
  "src/api/simulate-environments/harnessJobKeys"
);
const { default: MyEnvironmentsTab } = await import("../MyEnvironmentsTab");

const ENV_PAGE = {
  count: 3,
  next: null,
  previous: null,
  total_pages: 1,
  current_page: 1,
  results: [
    {
      id: "env-1",
      name: "Support Voice Env",
      agent_type: "voice",
      status: "completed",
      stage: "completed",
      scenario_count: 4,
      sub_goals_count: 6,
      runs_count: 1,
      last_updated: "2026-09-15T09:00:00Z",
      created_at: "2026-09-10T09:00:00Z",
    },
    {
      id: "env-2",
      name: "Billing Chat Env",
      agent_type: "chat",
      status: "completed",
      stage: "completed",
      scenario_count: 2,
      sub_goals_count: 3,
      runs_count: 0,
      last_updated: "2026-09-15T10:00:00Z",
      created_at: "2026-09-11T09:00:00Z",
    },
    {
      id: "env-3",
      name: "Triage Agent Env",
      agent_type: "chat",
      status: "failed",
      stage: "failed",
      scenario_count: 0,
      sub_goals_count: 0,
      runs_count: 0,
      last_updated: "2026-09-15T11:00:00Z",
      created_at: "2026-09-12T09:00:00Z",
    },
  ],
};

function renderTab() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MyEnvironmentsTab />
    </QueryClientProvider>,
  );
  return client;
}

const rowFor = (name) => screen.getByText(name).closest('[role="row"]');

describe("MyEnvironmentsTab bulk selection and delete", () => {
  beforeEach(() => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
    vi.mocked(enqueueSnackbar).mockReset();
    listHarnessEnvironments.mockReset();
    listHarnessEnvironments.mockResolvedValue(ENV_PAGE);
    deleteHarnessEnvironment.mockReset();
    deleteHarnessEnvironment.mockResolvedValue(undefined);
  });

  it("selects multiple environments, confirms deletion, and calls deleteHarnessEnvironment for each", async () => {
    const user = userEvent.setup();
    const client = renderTab();
    const agentsKey = ["agents", "connected", { page: 0 }];
    client.setQueryData(agentsKey, { results: [], count: 0 });
    await screen.findByText("Support Voice Env");

    await user.click(within(rowFor("Support Voice Env")).getByRole("checkbox"));
    await user.click(within(rowFor("Billing Chat Env")).getByRole("checkbox"));

    expect(screen.getByText(/2 selected/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Delete 2 environments?"),
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: /^Delete$/i }));

    await waitFor(() => {
      expect(deleteHarnessEnvironment).toHaveBeenCalledTimes(2);
    });
    expect(deleteHarnessEnvironment).toHaveBeenCalledWith("env-1");
    expect(deleteHarnessEnvironment).toHaveBeenCalledWith("env-2");
    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Deleted 2 environments.",
        { variant: "success" },
      );
    });
    expect(client.getQueryState(agentsKey).isInvalidated).toBe(true);
  });

  it("reports per-row failures via Promise.allSettled and keeps only failed rows selected", async () => {
    const user = userEvent.setup();
    deleteHarnessEnvironment.mockImplementation((id) =>
      id === "env-2"
        ? Promise.reject(new Error("Environment is locked"))
        : Promise.resolve(undefined),
    );
    renderTab();
    await screen.findByText("Support Voice Env");

    await user.click(within(rowFor("Support Voice Env")).getByRole("checkbox"));
    await user.click(within(rowFor("Billing Chat Env")).getByRole("checkbox"));

    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /^Delete$/i }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringContaining("Deleted 1 of 2 environments"),
        { variant: "warning" },
      );
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("Billing Chat Env"),
      { variant: "warning" },
    );
    expect(screen.getByText(/1 selected/i)).toBeInTheDocument();
  });

  it("drops the cached detail and job of the deleted environments only", async () => {
    const user = userEvent.setup();
    deleteHarnessEnvironment.mockImplementation((id) =>
      id === "env-1"
        ? Promise.reject(new Error("Environment is locked"))
        : Promise.resolve(undefined),
    );
    const client = renderTab();
    const cachedKeys = (id) => [
      harnessEnvironmentKey(id),
      harnessJobKeys.detail(id),
    ];
    ["env-1", "env-2", "env-3"]
      .flatMap(cachedKeys)
      .forEach((key) => client.setQueryData(key, { seeded: true }));
    await screen.findByText("Support Voice Env");

    await user.click(within(rowFor("Support Voice Env")).getByRole("checkbox"));
    await user.click(within(rowFor("Billing Chat Env")).getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /^Delete$/i }));

    await waitFor(() =>
      cachedKeys("env-2").forEach((key) =>
        expect(client.getQueryData(key)).toBeUndefined(),
      ),
    );
    ["env-1", "env-3"]
      .flatMap(cachedKeys)
      .forEach((key) =>
        expect(client.getQueryData(key)).toEqual({ seeded: true }),
      );
  });

  it("clears selection when filters change", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Support Voice Env");

    await user.click(within(rowFor("Support Voice Env")).getByRole("checkbox"));
    expect(screen.getByText(/1 selected/i)).toBeInTheDocument();

    const searchInput = screen.getByPlaceholderText(/Search by environment/i);
    await user.type(searchInput, "Billing");

    await waitFor(() => {
      expect(screen.queryByText(/selected/i)).not.toBeInTheDocument();
    });
  });

  it("disables bulk Delete with a viewer tooltip for Viewers", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Support Voice Env");

    await user.click(within(rowFor("Support Voice Env")).getByRole("checkbox"));
    expect(screen.getByText(/1 selected/i)).toBeInTheDocument();

    const deleteButton = screen.getByRole("button", { name: /^Delete$/i });
    expect(deleteButton).toBeDisabled();
    expect(
      screen.getByLabelText(`Delete: ${WORKSPACE_COPY.viewer.delete}`),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(deleteHarnessEnvironment).not.toHaveBeenCalled();
  });
});
