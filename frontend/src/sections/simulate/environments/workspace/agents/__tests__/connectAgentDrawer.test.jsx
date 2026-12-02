import { describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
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
  useConnectedAgents: listAgents,
}));
// The agent's production version is v1; its paged select has its own tests.
vi.mock("src/api/agents/agentDetail", () => ({
  useAgentDetail: (id) => ({ data: id ? { activeVersionId: "ver-1" } : null }),
  useAgentVersion: (id, versionId) => ({
    data: id && versionId ? { label: versionId.replace("ver-", "v") } : null,
  }),
}));
// Agent reading is off, as locally.
vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => ({
    data: { readingEnabled: false },
    isPending: false,
    isError: false,
  }),
}));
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

describe("ConnectAgentDrawer", () => {
  it("searches long lists on the server, and uses the picked agent's production version", async () => {
    agents.list = [1, 2, 3].map(agent);
    const onPick = vi.fn();
    const { unmount } = render(
      <ConnectAgentDrawer open env={{}} onClose={vi.fn()} onPick={onPick} />,
    );
    expect(screen.queryByPlaceholderText("Search chat agents")).toBeNull();
    const row = screen.getByRole("radio", { name: "Agent 2" });
    await userEvent.click(row);
    // Picking the same agent again keeps its version.
    await userEvent.click(row);
    const use = screen.getByRole("button", { name: "Use Agent 2 here" });
    await waitFor(() => expect(use).toBeEnabled());
    await userEvent.click(use);
    expect(onPick).toHaveBeenCalledWith(
      expect.objectContaining({
        agentId: "agent-2",
        versionId: "ver-1",
        versionLabel: "v1",
      }),
    );
    unmount();

    agents.list = [1, 2, 3, 4, 5, 6, 7].map(agent);
    render(
      <ConnectAgentDrawer open env={{}} onClose={vi.fn()} onPick={vi.fn()} />,
    );
    expect(listAgents).toHaveBeenLastCalledWith(
      expect.objectContaining({
        search: "",
        filters: { agent_type: ["text"] },
      }),
    );
    await userEvent.type(
      screen.getByPlaceholderText("Search chat agents"),
      "Agent 7",
    );
    await waitFor(() =>
      expect(listAgents).toHaveBeenLastCalledWith(
        expect.objectContaining({ search: "Agent 7" }),
      ),
    );
  });

  it("offers a chat environment only the ways that bring a chat agent", async () => {
    agents.list = [];
    render(
      <ConnectAgentDrawer open env={{}} onClose={vi.fn()} onPick={vi.fn()} />,
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Connect a chat agent" }),
    );
    expect(
      screen.getByText(
        "Code connections are unavailable because agent reading is turned off.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("GitHub")).toBeNull();
    expect(screen.getByText("Retell AI")).toBeInTheDocument();
    expect(screen.queryByText("Vapi")).toBeNull();
  });
});
