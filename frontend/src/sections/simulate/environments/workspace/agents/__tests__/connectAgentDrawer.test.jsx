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
// One object per agent, as React Query keeps it between renders.
const details = vi.hoisted(() => new Map());
vi.mock("src/api/agents/agentDetail", () => ({
  useAgentDetail: (id) => {
    if (id && !details.has(id))
      details.set(id, {
        data: { id, name: `Agent ${id}`, activeVersionId: "ver-1" },
      });
    return id ? details.get(id) : { data: null };
  },
  useAgentVersion: (id, versionId) => ({
    data: id && versionId ? { label: versionId.replace("ver-", "v") } : null,
  }),
}));
vi.mock(
  "src/sections/agent-playground/connected/detail/AgentVersionSelect",
  () => ({ default: ({ value }) => <div>{`version ${value}`}</div> }),
);

const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));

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

  it("connects a new agent on the Agents page, and connects it when it comes back", async () => {
    agents.list = [];
    const { unmount } = render(
      <ConnectAgentDrawer open env={{}} onClose={vi.fn()} onPick={vi.fn()} />,
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Connect a chat agent" }),
    );
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/agents/connect?returnTo=%2F",
    );
    unmount();

    // Back with an agent of this type and a version: connected at once.
    const onPick = vi.fn();
    render(
      <ConnectAgentDrawer
        env={{}}
        incomingAgentId="agent-9"
        onClose={vi.fn()}
        onPick={onPick}
      />,
    );
    await waitFor(() =>
      expect(onPick).toHaveBeenCalledWith(
        expect.objectContaining({
          agentId: "agent-9",
          versionId: "ver-1",
          versionLabel: "v1",
        }),
      ),
    );

    // Back with a voice agent on a chat environment: opens and says why.
    details.set("voice-1", {
      data: { id: "voice-1", name: "Caller", agentType: "voice" },
    });
    const onOpenIncoming = vi.fn();
    const { rerender } = render(
      <ConnectAgentDrawer
        env={{}}
        incomingAgentId="voice-1"
        onOpenIncoming={onOpenIncoming}
        onClose={vi.fn()}
        onPick={onPick}
      />,
    );
    await waitFor(() => expect(onOpenIncoming).toHaveBeenCalled());
    rerender(
      <ConnectAgentDrawer
        open
        env={{}}
        incomingAgentId="voice-1"
        onOpenIncoming={onOpenIncoming}
        onClose={vi.fn()}
        onPick={onPick}
      />,
    );
    expect(
      screen.getByText(
        "Caller is a voice agent; this environment tests a chat agent.",
      ),
    ).toBeInTheDocument();
    expect(onPick).toHaveBeenCalledTimes(1);
  });
});
