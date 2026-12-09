/* eslint-disable react/prop-types */
// A key is Full access (the default) or Read-only (Observe): the
// `observe:read` scope reads traces, runs and threads through the public
// query API and makes no other call. The create dialog offers the choice, the
// Keys table shows it, and a key's menu changes it.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  DEFAULT_KEY_ACCESS,
  KEY_ACCESS,
  createKeyBody,
  keyAccessLabel,
  keyScopesShown,
} from "../keyScopes";

const state = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  table: [],
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, post: state.post, delete: vi.fn() },
  endpoints: {
    keys: {
      getKeys: "/accounts/key/get_secret_keys/",
      generateSecretKey: "/accounts/key/generate_secret_key/",
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
      enableKey: "/accounts/key/enable_key/",
      setKeyScope: "/accounts/key/set_key_scope/",
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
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
vi.mock("@mui/x-date-pickers/DatePicker", () => ({
  DatePicker: ({ label }) => <input aria-label={label} />,
}));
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

import CreateApiKey from "../CreateApiKey";
import ActionMenu from "../ActionMenu";
import DevKeysView from "../dev-keys-view";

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
  state.post.mockReset().mockResolvedValue({
    data: {
      status: true,
      result: {
        key_id: "k1",
        key_name: "reader",
        api_key: "fixture_api",
        secret_key: "fixture_secret",
        scope: "observe:read",
      },
    },
  });
});
afterEach(() => cleanup());

function withClient(node) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

const row = (scope, extra = {}) => ({
  id: `key-${scope}`,
  type: "user",
  key_name: `Fixture ${scope} key`,
  api_key: "abcd**********wxyz",
  secret_key: "****wxyz",
  enabled: true,
  created_by: "Fixture Person",
  created_at: "2026-11-10T12:00:00Z",
  scope,
  ...extra,
});

describe("key access choices", () => {
  it("offers Full access and Read-only (Observe), full first", () => {
    expect(KEY_ACCESS.map((a) => a.value)).toEqual(["full", "observe:read"]);
    expect(DEFAULT_KEY_ACCESS).toBe("full");
    expect(keyScopesShown()).toBe(true);
  });

  it("sends scope only for a read-only key", () => {
    expect(createKeyBody("k", "observe:read")).toEqual({
      key_name: "k",
      scope: "observe:read",
    });
    expect(createKeyBody("k", "full")).toEqual({ key_name: "k" });
    expect(createKeyBody("k")).toEqual({ key_name: "k" });
  });

  it("labels a key by its scope; a key without one is full", () => {
    expect(keyAccessLabel("observe:read")).toBe("Read-only (Observe)");
    expect(keyAccessLabel("full")).toBe("Full access");
    expect(keyAccessLabel(undefined)).toBe("Full access");
  });
});

describe("Create a personal key: Access", () => {
  it("creates a read-only key", async () => {
    render(withClient(<CreateApiKey open onClose={vi.fn()} />));
    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "reader" },
    });
    fireEvent.click(screen.getByLabelText(/Read-only \(Observe\)/));
    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));

    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    expect(state.post.mock.calls[0][0]).toBe(
      "/accounts/key/generate_secret_key/",
    );
    expect(state.post.mock.calls[0][1]).toMatchObject({
      key_name: "reader",
      scope: "observe:read",
    });
    expect(await screen.findByTestId("created-key-access")).toHaveTextContent(
      "Read-only (Observe)",
    );
  });

  it("leaves scope out for a full-access key", async () => {
    render(withClient(<CreateApiKey open onClose={vi.fn()} />));
    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "writer" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));

    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    expect(state.post.mock.calls[0][1]).not.toHaveProperty("scope");
  });
});

describe("Keys table: access", () => {
  it("tags a read-only key beside its name; a full key has no tag", async () => {
    state.table = [row("full"), row("observe:read")];
    render(withClient(<DevKeysView />));
    await screen.findByText("Fixture full key");
    const name = (id) =>
      document.querySelector(
        `[role="row"][data-id="${id}"] [role="cell"][data-field="key_name"]`,
      );
    expect(name("key-full")).not.toHaveTextContent("Read-only");
    expect(name("key-observe:read")).toHaveTextContent("Read-only");
    expect(screen.getByLabelText("Read-only (Observe)")).toBeInTheDocument();
  });
});

describe("Key menu: change access", () => {
  const openMenu = (data) => {
    render(withClient(<ActionMenu data={data} onRefresh={vi.fn()} />));
    fireEvent.click(screen.getByRole("button"));
  };

  it("makes a full-access key read-only", async () => {
    openMenu(row("full"));
    fireEvent.click(screen.getByText("Make read-only"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Make read-only" }),
    );
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith("/accounts/key/set_key_scope/", {
        key_id: "key-full",
        scope: "observe:read",
      }),
    );
  });

  it("gives a read-only key full access back", async () => {
    openMenu(row("observe:read"));
    fireEvent.click(screen.getByText("Allow full access"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Allow full access" }),
    );
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith("/accounts/key/set_key_scope/", {
        key_id: "key-observe:read",
        scope: "full",
      }),
    );
  });

  it("offers no access change for a coding agent key", () => {
    openMenu(row("full", { type: "coding_agent" }));
    expect(screen.queryByText("Make read-only")).not.toBeInTheDocument();
  });

  it("offers no access change for a disabled key", () => {
    openMenu(row("full", { enabled: false }));
    expect(screen.queryByText("Make read-only")).not.toBeInTheDocument();
  });
});

describe("SDK snippet key", () => {
  it("offers no Access choice where the key is made to send data", () => {
    render(
      withClient(<CreateApiKey open onClose={vi.fn()} showAccess={false} />),
    );
    expect(screen.queryByTestId("key-access")).not.toBeInTheDocument();
  });
});
