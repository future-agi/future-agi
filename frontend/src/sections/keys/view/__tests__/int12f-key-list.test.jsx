/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import SettingsKeysPage from "src/pages/dashboard/settings/api-keys/ApiKeysLandingPage";
import DevKeysView from "../dev-keys-view";

const state = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: state.get, post: vi.fn(), delete: vi.fn() },
  endpoints: { keys: { getKeys: "/fixture/keys" } },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "fixture-user" } }),
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "fixture-user" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "fixture-org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "fixture-workspace" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/keys/view/CreateApiKey", () => ({ default: () => null }));
vi.mock("src/pages/dashboard/settings/api-keys/CreateApiKey", () => ({
  default: () => null,
}));

// The Settings grid fetches server rows; at phone width its only column is a card.
vi.mock("ag-grid-react", () => ({
  AgGridReact: React.forwardRef(function SettingsGrid(
    { columnDefs, serverSideDatasource },
    _ref,
  ) {
    const [rows, setRows] = React.useState([]);
    React.useEffect(() => {
      serverSideDatasource.getRows({
        request: { startRow: 0, endRow: 10 },
        success: ({ rowData }) => setRows(rowData),
        fail: vi.fn(),
      });
    }, [serverSideDatasource]);
    return rows.map((data) => {
      const Card = columnDefs[0].cellRenderer;
      return <Card key={data.id} data={data} />;
    });
  }),
}));

vi.mock("src/components/data-table", () => ({
  DataTable: ({ columns, data }) => (
    <div role="table">
      <div role="row">
        {columns.map(({ id, header }) => (
          <div role="columnheader" key={id}>
            {header}
          </div>
        ))}
      </div>
      {data.map((row) => (
        <div role="row" key={row.id}>
          {columns.map(({ id, accessorKey, cell }) => (
            <div role="cell" key={id} data-field={id}>
              {cell?.({
                getValue: () => row[accessorKey],
                row: { original: row },
              })}
            </div>
          ))}
        </div>
      ))}
    </div>
  ),
  DataTablePagination: () => null,
}));

const FIXTURES = [
  {
    id: "fixture-1",
    key_name: "Fixture key",
    enabled: true,
    scope: "observe:read",
  },
  {
    id: "fixture-2",
    key_name: "Paused fixture",
    enabled: false,
    is_expired: false,
  },
  {
    id: "fixture-3",
    key_name: "Old fixture",
    enabled: false,
    is_expired: true,
  },
].map((row) => ({ type: "user", ...row }));

beforeEach(() => {
  state.get.mockReset().mockResolvedValue({
    data: { status: true, result: { table: FIXTURES } },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function renderList(page, width) {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: [...query.matchAll(/(min|max)-width:\s*([\d.]+)px/g)].every(
      ([, edge, value]) =>
        edge === "min" ? width >= Number(value) : width <= Number(value),
    ),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{page}</QueryClientProvider>,
  );
}

it("puts each Build key status in its own desktop cell, separate from access", async () => {
  renderList(<DevKeysView />, 1440);
  await screen.findByText("Fixture key");
  expect(
    screen.queryByRole("columnheader", { name: "Status" }),
  ).toBeInTheDocument();
  for (const [index, status] of ["Active", "Disabled", "Expired"].entries()) {
    const row = screen
      .getByText(FIXTURES[index].key_name)
      .closest('[role="row"]');
    expect(row.querySelector('[data-field="status"]')).toHaveTextContent(
      status,
    );
    expect(row.querySelector('[data-field="key_name"]')).not.toHaveTextContent(
      status,
    );
  }
  expect(screen.getByText("Read-only")).toBeInTheDocument();
});

it.each([
  ["Build", DevKeysView, "key-card"],
  ["Settings", SettingsKeysPage, "api-key-card"],
])(
  "shows an explicit status for every %s key on a phone",
  async (_view, Page, testId) => {
    renderList(<Page />, 390);
    const cards = await screen.findAllByTestId(testId);
    for (const [index, status] of ["Active", "Disabled", "Expired"].entries()) {
      const card = within(cards[index]);
      expect(card.getByText(FIXTURES[index].key_name)).toBeVisible();
      expect(card.queryByText(status)).toBeVisible();
      if (status === "Expired")
        expect(card.queryByText("Disabled")).not.toBeInTheDocument();
    }
  },
);

it("prints Actions on the wide Build row button and names its key to assistive technology", async () => {
  renderList(<DevKeysView />, 1440);
  const button = await screen.findByRole("button", {
    name: "Actions for Fixture key",
  });
  expect(button).toBeVisible();
  expect(button).toHaveTextContent(/^Actions$/);
});
