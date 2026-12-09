/* eslint-disable react/prop-types */
// The Keys table shows each key's masked hint as the server sent it, so a
// person can tell their keys apart (as production does). The list never
// builds a hint itself, never shows a value without a star, and never offers
// a copy action: the full secret is copied only in the one-time reveal.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DevKeysView from "src/sections/keys/view/dev-keys-view";

const state = vi.hoisted(() => ({
  get: vi.fn(),
  table: [],
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, post: vi.fn(), delete: vi.fn() },
  endpoints: {
    keys: {
      getKeys: "/accounts/key/get_secret_keys/",
      generateSecretKey: "/accounts/key/generate_secret_key/",
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
      enableKey: "/accounts/key/enable_key/",
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "fixture-person" } }),
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "fixture-person" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "fixture-org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "fixture-workspace",
    currentWorkspaceName: "Fixture workspace",
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/page-header", () => ({
  default: ({ title }) => <h1>{title}</h1>,
}));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: ({ placeholder, searchQuery, onChange }) => (
    <input aria-label={placeholder} value={searchQuery} onChange={onChange} />
  ),
}));
// The grid has no layout in jsdom: render each column's own cell, named by
// its column, the way DataTable hands getValue() the row's field.
vi.mock("src/components/data-table", () => ({
  DataTable: ({ columns, data }) => (
    <div role="table" aria-label="Keys">
      {data.map((row) => (
        <div role="row" key={row.id} data-id={row.id}>
          {columns.map((col) => (
            <div role="cell" key={col.id} data-field={col.id}>
              {col.cell
                ? col.cell({
                    getValue: () => row[col.accessorKey],
                    row: { original: row },
                  })
                : row[col.accessorKey]}
            </div>
          ))}
        </div>
      ))}
    </div>
  ),
  DataTablePagination: () => null,
}));

// matchMedia answers for a viewport width, so a phone and a desktop render.
function setViewport(width) {
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (max ? width <= Number(max[1]) : true) &&
      (min ? width >= Number(min[1]) : true);
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
}

beforeEach(() => {
  state.table = [];
  state.get.mockReset().mockImplementation(async () => ({
    data: {
      status: true,
      result: {
        table: state.table,
        metadata: { totalRows: state.table.length },
      },
    },
  }));
});
afterEach(() => {
  cleanup();
});

function withClient(node) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

const keyRow = (id, name, api_key) => ({
  id,
  type: "user",
  key_name: name,
  api_key,
  secret_key: "****wxyz",
  enabled: true,
  created_by: "Fixture Person",
  created_at: "2026-11-10T12:00:00Z",
});

const TWO_KEYS = [
  keyRow("key-1", "Fixture key one", "abcd**********wxyz"),
  keyRow("key-2", "Fixture key two", "efgh**********stuv"),
];

async function renderKeys() {
  state.table = TWO_KEYS;
  render(withClient(<DevKeysView />));
  await screen.findByText("Fixture key one");
}

describe("Keys list below 640 px", () => {
  it("shows one stacked card per key instead of the grid", async () => {
    setViewport(390);
    await renderKeys();
    expect(screen.queryByRole("table", { name: "Keys" })).toBeNull();
    expect(screen.getAllByTestId("key-card")).toHaveLength(2);
  });

  it("puts the name, the masked prefix and the created date on each card", async () => {
    setViewport(390);
    await renderKeys();
    const card = screen.getAllByTestId("key-card")[0];
    expect(within(card).getByText("Fixture key one")).toBeTruthy();
    expect(within(card).getByText("abcd**********wxyz")).toBeTruthy();
    expect(within(card).getByText(/10 Nov 2026/)).toBeTruthy();
    expect(within(card).queryByText(/11-10-2026/)).toBeNull();
  });

  it("leaves the secret hint off the card", async () => {
    setViewport(390);
    await renderKeys();
    const card = screen.getAllByTestId("key-card")[0];
    expect(within(card).queryByText("****wxyz")).toBeNull();
  });

  it("offers each key's actions in a menu on its card", async () => {
    setViewport(390);
    await renderKeys();
    const card = screen.getAllByTestId("key-card")[1];
    expect(
      within(card).getByRole("button", { name: "Actions for Fixture key two" }),
    ).toBeTruthy();
  });
});

describe("Keys list at desktop width", () => {
  it("keeps the grid and shows no cards", async () => {
    setViewport(1440);
    await renderKeys();
    expect(screen.getByRole("table", { name: "Keys" })).toBeTruthy();
    expect(screen.queryAllByTestId("key-card")).toHaveLength(0);
  });
});
