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
import Scenarios from "../Scenarios";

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

const LIST_URL = "/simulate/scenarios/";
// Sent with every Scenarios list request, beside page and agent_type.
const SENT = { limit: 25, search: "" };

const scenarios = (counts: AgentTypeCounts) =>
  makeRows(counts, ({ id, name, agentType }) => ({
    id,
    name,
    source: "A caller asks to move a booking",
    scenario_type: "script",
    status: "Completed",
    agent_type: agentType,
  }));

describe("Scenarios agent type filter", () => {
  it("sends the chosen agent type and lists only scenarios of that type", async () => {
    const adapter = serveList(scenarios({ text: 24, voice: 2 }));
    renderList(<Scenarios />);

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
    const adapter = serveList(scenarios({ text: 24, voice: 2 }));
    renderList(<Scenarios />);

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

  it("keeps the toolbar and shows the table's empty message when no scenario has the chosen type, and All agent types lists every scenario again", async () => {
    const adapter = serveList(scenarios({ voice: 3 }));
    renderList(<Scenarios />);

    await screen.findByText("1–3 of 3");

    await pickAgentType("Chat");
    // The empty message waits for the load to finish; while loading the
    // footer reads 0 of 0 whatever the result.
    await waitFor(() => expect(tableText()).toEqual(["No scenarios found"]));
    expect(screen.getByText("0 of 0")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
    expect(agentTypeSelect()).toHaveTextContent("Chat");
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
});
