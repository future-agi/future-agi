/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import DevKeysView from "../dev-keys-view";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: vi.fn(), delete: vi.fn() },
  endpoints: {
    keys: {
      getKeys: "/accounts/key/get_secret_keys/",
      generateSecretKey: "/accounts/key/generate_secret_key/",
      enableKey: "/accounts/key/enable_key/",
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

vi.mock("src/components/data-table/DataTable", () => ({
  default: ({ columns, data }) => {
    const { cell } = columns.find((column) => column.id === "key_name");
    return (
      <div data-testid="keys-rows">
        {data.map((row) => (
          <div key={row.id} data-testid={`key-${row.id}`}>
            {cell({ getValue: () => row.key_name, row: { original: row } })}
          </div>
        ))}
      </div>
    );
  },
}));

vi.mock("src/components/data-table/DataTablePagination", () => ({
  default: () => null,
}));

vi.mock("@mui/x-date-pickers/DatePicker", () => ({
  DatePicker: ({ label }) => <input aria-label={label} />,
}));

// A row of get_secret_keys (futureagi/accounts/views/keys.py). The masked
// values are visibly synthetic.
const keyRow = (id, key_name, type, extra = {}) => ({
  id,
  key_name,
  api_key: "abcd**********wxyz",
  secret_key: "****wxyz",
  created_by: "Fixture Owner",
  created_at: "2026-11-10T12:00:00Z",
  enabled: true,
  type,
  can_switch: true,
  expires_at: null,
  is_expired: false,
  scope: "full",
  retired_at: null,
  ...extra,
});

const answerWith = (table) =>
  mocks.get.mockResolvedValue({
    data: {
      status: true,
      result: {
        metadata: {
          total_rows: table.length,
          total_pages: 1,
          page_number: 0,
          page_size: 25,
        },
        table,
      },
    },
  });

const renderView = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <DevKeysView />
    </QueryClientProvider>,
  );

describe("DevKeysView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    answerWith([keyRow("k1", "ci key", "user")]);
  });

  it("lists every kind of key and names the kind of those that are not personal", async () => {
    answerWith([
      keyRow("k1", "ci key", "user"),
      keyRow("k2", "reader key", "user", { scope: "observe:read" }),
      keyRow("k3", "system_org_key", "system"),
      keyRow("k4", "editor key", "mcp"),
      keyRow("k5", "agent key", "coding_agent"),
      keyRow("k6", "trainer key", "rl_trainer"),
    ]);
    renderView();

    await screen.findByText("ci key");
    expect(mocks.get.mock.calls[0][1].params).not.toHaveProperty("type");
    const shown = (id) => screen.getByTestId(`key-${id}`).textContent;
    // The name, the status and, only where there is something to say, the kind.
    expect(shown("k1")).toBe("ci keyActive");
    expect(shown("k2")).toBe("reader keyActiveRead-only (Observe)");
    expect(shown("k3")).toBe("system_org_keyActiveSystem key");
    expect(shown("k4")).toBe("editor keyActiveMCP key");
    expect(shown("k5")).toBe("agent keyActiveCoding agent key");
    expect(shown("k6")).toBe("trainer keyActiveRL trainer key");
  });

  it("shows each key as a card with its full name on a phone", async () => {
    answerWith([
      keyRow("k1", "ci key", "user", { scope: "observe:read" }),
      keyRow("k3", "system_org_key", "system"),
    ]);
    const before = window.matchMedia;
    window.matchMedia = (query) => ({
      ...before(query),
      matches: /max-width:\s*639/.test(query),
    });
    try {
      renderView();
      const cards = await screen.findAllByTestId("key-card");
      expect(cards.map((card) => card.textContent)).toEqual([
        expect.stringContaining("ci keyActiveRead-only (Observe)"),
        expect.stringContaining("system_org_keyActiveSystem key"),
      ]);
      expect(screen.queryByTestId("keys-rows")).toBeNull();
    } finally {
      window.matchMedia = before;
    }
  });

  it("lists the keys without mounting the create dialog", async () => {
    renderView();

    expect(await screen.findByText("ci key")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledWith(
      "/accounts/key/get_secret_keys/",
      expect.anything(),
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Key name/)).not.toBeInTheDocument();
  });

  it("loads the create dialog when Add API Key is clicked", async () => {
    renderView();
    await screen.findByText("ci key");

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));

    expect(
      await screen.findByRole("dialog", {}, { timeout: 5000 }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Key name/)).toBeInTheDocument();
    expect(screen.getByLabelText("Expires on (optional)")).toBeInTheDocument();
  });
});
