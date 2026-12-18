/* eslint-disable react/prop-types */
// Agents list, round 4: one View Docs, Create Agent locked over a failed
// list, a recovered empty list that reads as the first-run empty state, and
// cards instead of a clipped table on a phone.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { fmtTimeRelative } from "src/sections/common/format/fmt";
import AgentListView from "../AgentListView";

const h = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => h.get(...args) },
  endpoints: { agentPlayground: { listGraphs: "/graphs/" } },
}));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ emptyMessage }) => (
    <div data-testid="agents-table">{emptyMessage}</div>
  ),
  DataTablePagination: () => <div data-testid="agents-pagination" />,
}));
vi.mock("src/sections/agent-playground/hooks/useCanEditAgent", () => ({
  default: () => ({ canCreate: true, canUpdate: true, canDelete: true }),
}));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ show, title, children }) => (
    <span data-tooltip={show ? title : undefined}>{children}</span>
  ),
}));
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteGraphs: () => ({ mutate: vi.fn(), isPending: false }),
}));

const graph = (id, name) => ({
  id,
  name,
  description: "",
  node_count: 3,
  created_by: { name: "Asha" },
  collaborators: [],
  active_version_id: null,
  created_at: "2026-11-01T10:00:00Z",
  updated_at: "2026-11-02T10:00:00Z",
});
const reply = (graphs) => ({
  data: { result: { graphs, metadata: { total_count: graphs.length } } },
});

const phone = (on) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: on && /max-width/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

function renderList(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AgentListView {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  phone(false);
});
afterEach(cleanup);

describe("Agents list View Docs", () => {
  it("shows one View Docs, not one in the header and one in the toolbar", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    await screen.findByTestId("agents-table");
    expect(screen.getAllByText("View Docs")).toHaveLength(1);
  });

  it("shows one View Docs on a phone too", async () => {
    phone(true);
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    await screen.findByRole("list", { name: "Agents" });
    expect(screen.getAllByText("View Docs")).toHaveLength(1);
  });
});

describe("Agents list over a failed read", () => {
  it("locks Create Agent and says why", async () => {
    h.get.mockRejectedValue(new Error("boom"));
    renderList();
    await screen.findByText("Couldn't load agents");
    const create = screen.getByRole("button", { name: "Create Agent" });
    expect(create).toBeDisabled();
    expect(create.closest("[data-tooltip]")).toHaveAttribute(
      "data-tooltip",
      "The agents list didn't load.",
    );
  });

  it("unlocks Create Agent when the list is back", async () => {
    h.get.mockRejectedValueOnce(new Error("boom"));
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByTestId("agents-table");
    expect(screen.getByRole("button", { name: "Create Agent" })).toBeEnabled();
  });
});

describe("Agents list recovered on an empty org", () => {
  it("shows the first-run empty state, not a bare table", async () => {
    h.get.mockRejectedValueOnce(new Error("boom"));
    h.get.mockResolvedValue(reply([]));
    renderList();
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByText("No agents yet");
    expect(screen.queryByTestId("agents-table")).toBeNull();
    expect(screen.queryByText("No agents found")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Create agent" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Read the docs/ })).toBeVisible();
  });

  it("keeps the table with its message for a search that finds nothing", async () => {
    h.get.mockResolvedValueOnce(reply([graph("a", "Support agent")]));
    h.get.mockResolvedValue(reply([]));
    renderList();
    await screen.findByTestId("agents-table");
    fireEvent.change(screen.getByPlaceholderText("Search"), {
      target: { value: "zzz" },
    });
    await waitFor(() =>
      expect(screen.getByTestId("agents-table")).toHaveTextContent(
        "No agents found",
      ),
    );
    expect(screen.queryByText("No agents yet")).toBeNull();
  });
});

describe("Agents list on a phone", () => {
  it("shows one card per agent with its name, nodes and creator", async () => {
    phone(true);
    h.get.mockResolvedValue(
      reply([graph("a", "Support agent"), graph("b", "Triage agent")]),
    );
    renderList();
    const list = await screen.findByRole("list", { name: "Agents" });
    expect(screen.queryByTestId("agents-table")).toBeNull();
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(within(items[0]).getByText("Support agent")).toBeVisible();
    expect(within(items[0]).getByText(/3 nodes/)).toBeVisible();
    expect(within(items[0]).getByText(/Asha/)).toBeVisible();
  });

  it("says when a card's agent was updated in relative words, not as day-month digits", async () => {
    phone(true);
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const list = await screen.findByRole("list", { name: "Agents" });
    const card = within(list).getAllByRole("listitem")[0];
    expect(
      within(card).getByText(
        new RegExp(`Updated ${fmtTimeRelative("2026-11-02T10:00:00Z")}`),
      ),
    ).toBeVisible();
    expect(card).not.toHaveTextContent("02-11-2026");
  });

  it("checking a card shows the bulk actions bar with Delete", async () => {
    phone(true);
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const box = await screen.findByRole("checkbox", {
      name: "Select Support agent",
    });
    expect(screen.queryByRole("button", { name: /Delete/ })).toBeNull();
    fireEvent.click(box);
    expect(screen.getByRole("button", { name: /Delete/ })).toBeVisible();
  });

  it("keeps the table on a wide screen", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    await screen.findByTestId("agents-table");
    expect(screen.queryByRole("list", { name: "Agents" })).toBeNull();
  });
});
