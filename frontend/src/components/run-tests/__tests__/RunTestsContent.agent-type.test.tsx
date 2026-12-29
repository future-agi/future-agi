import type { ComponentType } from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  type AgentTypeCounts,
  agentTypeSelect,
  expectLastRequest,
  makeRows,
  pickAgentType,
  renderList,
  sentRequests,
  serveList,
  tableText,
} from "src/components/scenarios/__tests__/checkAgentTypeFilter";
import RunTestsContentJs from "../RunTestsContent";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// The DataTable props the table stub reads.
type DataTableStubProps = {
  data: { id: string; name: string }[];
  isLoading: boolean;
  emptyMessage: string;
};

// The table lists its rows' names, or its empty message once a load finds
// none. The pagination footer is the real one.
vi.mock("src/components/data-table", async () => {
  const { createElement } = await import("react");
  const { default: DataTablePagination } = await import(
    "src/components/data-table/DataTablePagination"
  );
  const DataTable = ({ data, isLoading, emptyMessage }: DataTableStubProps) =>
    createElement(
      "ul",
      { "aria-label": "Rows" },
      data.map((row) => createElement("li", { key: row.id }, row.name)),
      !isLoading && data.length === 0
        ? createElement("li", { key: "empty" }, emptyMessage)
        : null,
    );
  return { DataTable, DataTablePagination };
});

// RunTestsContent is JS with propTypes only; type the props these tests pass.
const RunTestsContent = RunTestsContentJs as unknown as ComponentType<{
  simulationType?: string;
  promptTemplateId?: string;
  showHeader?: boolean;
  showSearch?: boolean;
  onCreateClick?: () => void;
}>;

const LIST_URL = "/simulate/run-tests/";
// Sent with every Run Simulation list request, beside page and agent_type.
// The page lists every source, so it sends no simulation_type.
const SENT = { limit: 25, search: "", summary: true };
const PROMPT_TEMPLATE_ID = "5f0c3b8e-2d1a-4c6b-9e7f-1a2b3c4d5e6f";

const simulations = (
  counts: AgentTypeCounts,
  sourceType = "agent_definition",
) =>
  makeRows(counts, ({ id, name, agentType }) => ({
    id,
    name,
    source_type: sourceType,
    agent_definition_detail: {
      agent_name: `${name} agent`,
      agent_type: agentType,
    },
  }));

// As the Run Simulation page renders it.
const renderRunSimulation = () =>
  renderList(<RunTestsContent showHeader showSearch onCreateClick={vi.fn()} />);

describe("Run Simulation agent type filter", () => {
  it("sends the chosen agent type and lists only simulations of that type", async () => {
    const adapter = serveList(simulations({ text: 24, voice: 2 }));
    renderRunSimulation();

    await screen.findByText("1–25 of 26");
    expect(agentTypeSelect()).toHaveTextContent("All agent types");
    expectLastRequest(adapter, LIST_URL, { ...SENT, page: 1 });

    await pickAgentType("Voice");
    await screen.findByText("1–2 of 2");
    expect(tableText()).toEqual(["Voice 1", "Voice 2"]);
    expectLastRequest(adapter, LIST_URL, {
      ...SENT,
      page: 1,
      agent_type: "voice",
    });

    await pickAgentType("Chat");
    await screen.findByText("1–24 of 24");
    expectLastRequest(adapter, LIST_URL, {
      ...SENT,
      page: 1,
      agent_type: "text",
    });
  });

  it("returns to the first page when the agent type changes", async () => {
    const adapter = serveList(simulations({ text: 24, voice: 2 }));
    renderRunSimulation();

    await screen.findByText("1–25 of 26");
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await screen.findByText("26–26 of 26");
    expectLastRequest(adapter, LIST_URL, { ...SENT, page: 2 });

    await pickAgentType("Voice");
    await screen.findByText("1–2 of 2");
    expect(tableText()).toEqual(["Voice 1", "Voice 2"]);
    // No request asks for the page from before with the new type.
    const voicePages = sentRequests(adapter)
      .filter((params) => params.agent_type === "voice")
      .map((params) => params.page);
    expect(voicePages).not.toHaveLength(0);
    expect(voicePages.every((page) => page === 1)).toBe(true);
  });

  it("keeps the toolbar and its actions with the table's empty message when no simulation has the chosen type, and All agent types lists every simulation again", async () => {
    const adapter = serveList(simulations({ voice: 3 }));
    renderRunSimulation();

    await screen.findByText("1–3 of 3");

    await pickAgentType("Chat");
    // The empty message waits for the load to finish; while loading the
    // footer reads 0 of 0 whatever the result. The first-run screen shares
    // its title, so read the message from the table.
    await waitFor(() => expect(tableText()).toEqual(["No tests found"]));
    expect(screen.getByText("0 of 0")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
    expect(agentTypeSelect()).toHaveTextContent("Chat");
    expect(screen.getByRole("link", { name: "View Docs" })).toBeInTheDocument();
    expectLastRequest(adapter, LIST_URL, {
      ...SENT,
      page: 1,
      agent_type: "text",
    });

    await pickAgentType("All agent types");
    await screen.findByText("1–3 of 3");
    expect(tableText()).toEqual(["Voice 1", "Voice 2", "Voice 3"]);
    // The full list shows from the cache at once, then is fetched again with
    // no agent type.
    await waitFor(() =>
      expectLastRequest(adapter, LIST_URL, { ...SENT, page: 1 }),
    );
  });

  it("offers no agent type filter on prompt simulations, which all run as Chat", async () => {
    const adapter = serveList(simulations({ text: 3 }, "prompt"));
    renderList(
      <RunTestsContent
        simulationType="prompt"
        promptTemplateId={PROMPT_TEMPLATE_ID}
        showHeader={false}
        showSearch
        onCreateClick={vi.fn()}
      />,
    );

    await screen.findByText("1–3 of 3");
    expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Agent type" })).toBeNull();
    expectLastRequest(adapter, LIST_URL, {
      ...SENT,
      page: 1,
      simulation_type: "prompt",
      prompt_template_id: PROMPT_TEMPLATE_ID,
    });
  });
});
