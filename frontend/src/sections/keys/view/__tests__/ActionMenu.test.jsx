import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import ActionMenu from "../ActionMenu";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), delete: vi.fn() },
  endpoints: {
    keys: {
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

const openMenu = (data) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ActionMenu data={data} onRefresh={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button"));
};

describe("ActionMenu expiry", () => {
  it("offers Re-enable for a key an admin disabled", () => {
    openMenu({
      id: "k1",
      key_name: "disabled",
      type: "user",
      enabled: false,
      expires_at: null,
      is_expired: false,
    });

    expect(screen.getByText("Re-enable key")).toBeInTheDocument();
  });

  it("does not offer Re-enable for an expired key", () => {
    openMenu({
      id: "k2",
      key_name: "expired",
      type: "user",
      enabled: false,
      expires_at: "2026-01-15T12:00:00Z",
      is_expired: true,
    });

    expect(screen.queryByText("Re-enable key")).not.toBeInTheDocument();
    expect(screen.getByText("Delete Key")).toBeInTheDocument();
  });
});

describe("ActionMenu confirm dialogs", () => {
  const key = (overrides) => ({
    id: "k3",
    key_name: "test key",
    type: "user",
    enabled: true,
    expires_at: null,
    is_expired: false,
    ...overrides,
  });

  const openDialog = async (data, menuItem) => {
    openMenu(data);
    fireEvent.click(screen.getByRole("menuitem", { name: menuItem }));
    return screen.findByRole("dialog");
  };

  const expectBoldName = (dialog, name) => {
    const bold = dialog.querySelectorAll("strong");
    expect(bold).toHaveLength(1);
    expect(bold[0].textContent).toBe(name);
  };

  it.each([
    { item: "Delete Key", enabled: true, verb: "delete" },
    { item: "Disable Key", enabled: true, verb: "disable" },
    { item: "Re-enable key", enabled: false, verb: "re-enable" },
  ])("shows the key name in bold in the $item dialog", async (c) => {
    const data = key({ key_name: "ci key", enabled: c.enabled });
    const dialog = await openDialog(data, c.item);

    expect(
      within(dialog).getByText(`Are you sure you want to ${c.verb} ?`),
    ).toBeInTheDocument();
    expectBoldName(dialog, "ci key");
  });

  it.each(["_internal_ key", "*star* key", "prod - eu -- old", "team # 2"])(
    "shows the name %s exactly as typed",
    async (name) => {
      const dialog = await openDialog(key({ key_name: name }), "Delete Key");

      expectBoldName(dialog, name);
      expect(within(dialog).queryByRole("list")).not.toBeInTheDocument();
      expect(dialog.querySelector("em")).toBeNull();
    },
  );
});
