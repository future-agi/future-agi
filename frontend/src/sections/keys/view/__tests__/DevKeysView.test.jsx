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
  default: ({ data }) => (
    <div data-testid="keys-rows">
      {data.map((row) => (
        <span key={row.id}>{row.key_name}</span>
      ))}
    </div>
  ),
}));

vi.mock("src/components/data-table/DataTablePagination", () => ({
  default: () => null,
}));

vi.mock("@mui/x-date-pickers/DatePicker", () => ({
  DatePicker: ({ label }) => <input aria-label={label} />,
}));

const renderView = () =>
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <DevKeysView />
    </QueryClientProvider>,
  );

describe("DevKeysView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({
      data: {
        status: true,
        result: {
          table: [{ id: "k1", key_name: "ci key", enabled: true }],
          metadata: { total_rows: 1 },
        },
      },
    });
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
