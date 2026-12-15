/* eslint-disable react/prop-types */
// Agents list, populated: plain headers, one date convention, no pager when
// everything fits, collaborators by name, a row hover, and a phone card with
// both dates on one meta line.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Box } from "@mui/material";
import { MemoryRouter } from "react-router-dom";
import AgentListView from "../AgentListView";

const h = vi.hoisted(() => ({ get: vi.fn(), tableProps: null }));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => h.get(...args) },
  endpoints: { agentPlayground: { listGraphs: "/graphs/" } },
}));
vi.mock("src/components/data-table", () => ({
  DataTable: (props) => {
    h.tableProps = props;
    return (
      <table data-testid="agents-table">
        <thead>
          <tr>
            {props.columns.map((c) => (
              <th key={c.id}>{c.header}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {props.data.map((row) => (
            <tr key={row.id}>
              {props.columns.map((c) => (
                <td key={c.id}>
                  {c.cell?.({
                    getValue: () => row[c.accessorKey],
                    row: { original: row },
                  })}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    );
  },
  DataTablePagination: () => <div data-testid="agents-pagination" />,
}));
vi.mock("src/sections/agent-playground/hooks/useCanEditAgent", () => ({
  default: () => ({ canCreate: true, canUpdate: true, canDelete: true }),
}));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ title, children }) => <span data-tip={title}>{children}</span>,
}));
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteGraphs: () => ({ mutate: vi.fn(), isPending: false }),
}));

// The table mounts while the read is pending: wait for its rows.
const loadedTable = async () => {
  const table = await screen.findByTestId("agents-table");
  await waitFor(() => expect(h.tableProps.data.length).toBeGreaterThan(0));
  return table;
};

const graph = (id, name, extra = {}) => ({
  id,
  name,
  description: "",
  node_count: 3,
  created_by: { name: "Asha" },
  collaborators: [{ name: "Ravi Kumar", email: "ravi@example.com" }],
  active_version_id: null,
  created_at: "2026-11-01T10:00:00Z",
  updated_at: "2026-11-02T10:00:00Z",
  ...extra,
});
const reply = (graphs, total = graphs.length) => ({
  data: { result: { graphs, metadata: { total_count: total } } },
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

function renderList() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AgentListView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  phone(false);
});
afterEach(cleanup);

describe("Agents table, populated", () => {
  it("uses plain headers and one date convention", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const table = await loadedTable();
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((th) => th.textContent);
    expect(headers).toEqual([
      "Agent Name",
      "Nodes",
      "Created by",
      "Collaborators",
      "Created",
      "Updated",
    ]);
  });

  it("names a collaborator on hover instead of showing only their address", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const table = await loadedTable();
    expect(
      table.querySelector('[data-tip="Ravi Kumar"], [data-tip^="Ravi Kumar"]'),
    ).not.toBeNull();
  });

  it("hides the pager when everything fits on one page", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    await screen.findByTestId("agents-table");
    expect(screen.queryByTestId("agents-pagination")).toBeNull();
  });

  it("keeps the pager when there is more than one page", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")], 60));
    renderList();
    await loadedTable();
    expect(screen.getByTestId("agents-pagination")).toBeInTheDocument();
  });
});

describe("Agents on a phone", () => {
  it("shows both dates on one meta line and a full-width search", async () => {
    phone(true);
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const list = await screen.findByRole("list", { name: "Agents" });
    const meta = within(list).getByText(/3 nodes/);
    expect(meta.textContent).toMatch(/Created 1 Nov/);
    expect(meta.textContent).toMatch(/Updated /);
    const search = screen.getByPlaceholderText("Search");
    expect(getComputedStyle(search.closest(".MuiTextField-root")).width).toBe(
      "100%",
    );
  });

  it("gives the search the cards' whole width: no spacer beside it", async () => {
    phone(true);
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    await screen.findByRole("list", { name: "Agents" });
    expect(screen.queryByTestId("toolbar-spacer")).toBeNull();
  });
});

describe("Agents table, row affordance", () => {
  it("shows each row's checkbox on hover or once a row is selected", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    await screen.findByTestId("agents-table");
    expect(h.tableProps.enableSelection).toBe(true);
    expect(h.tableProps.selectOnHover).toBe(true);
  });

  it("styles the name as the row's link in the primary colour", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const table = await loadedTable();
    const link = within(table).getByTestId("agent-name-link");
    expect(link.textContent).toBe("Support agent");
    const probe = render(
      <Box sx={{ color: "primary.main" }} data-testid="primary-probe" />,
    );
    expect(getComputedStyle(link).color).toBe(
      getComputedStyle(probe.getByTestId("primary-probe")).color,
    );
    expect(getComputedStyle(link).color).not.toBe("rgba(0, 0, 0, 0.87)");
  });

  it("draws collaborator avatars on the theme's avatar tile", async () => {
    h.get.mockResolvedValue(reply([graph("a", "Support agent")]));
    renderList();
    const table = await loadedTable();
    const avatar = table.querySelector(".MuiAvatar-root");
    expect(avatar.getAttribute("data-avatar-tile")).toBe("theme");
    // A hairline in the theme's divider colour keeps the light tile visible
    // on the white row.
    const ring = getComputedStyle(avatar).boxShadow;
    expect(ring).not.toBe("");
    expect(ring).not.toBe("none");
  });
});
