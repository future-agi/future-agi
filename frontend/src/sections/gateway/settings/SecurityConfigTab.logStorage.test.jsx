import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import SecurityConfigTab from "./SecurityConfigTab";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    settings: {
      v2: {
        retention: "/usage/v2/retention/",
        retentionUpdate: "/usage/v2/retention/update/",
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const renderTab = () =>
  render(
    <SecurityConfigTab
      privacy={{}}
      onPrivacyChange={vi.fn()}
      onIpAclChange={vi.fn()}
      onToolPolicyChange={vi.fn()}
    />,
  );

const openSelect = () =>
  fireEvent.mouseDown(
    within(screen.getByTestId("gateway-log-storage-section")).getByRole(
      "combobox",
    ),
  );

describe("SecurityConfigTab gateway request log storage", () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
    enqueueSnackbar.mockReset();
  });

  it("offers only the storage modes the retention API accepts", async () => {
    get.mockResolvedValue({
      data: { result: { gateway_log_storage_mode: "raw_050" } },
    });
    renderTab();
    await waitFor(() => expect(get).toHaveBeenCalled());
    openSelect();
    const values = within(screen.getByRole("listbox"))
      .getAllByRole("option")
      .map((option) => option.getAttribute("data-value"));
    expect(values).toEqual(["off", "raw_050", "observe_100"]);
  });

  it("shows an aliased saved mode under its canonical option", async () => {
    get.mockResolvedValue({
      data: { result: { gateway_log_storage_mode: "indexed" } },
    });
    renderTab();
    const section = screen.getByTestId("gateway-log-storage-section");
    await waitFor(() =>
      expect(within(section).getByRole("combobox")).toHaveTextContent(
        "Full Observe traces",
      ),
    );
  });

  it("saves the chosen mode through the retention update endpoint", async () => {
    get.mockResolvedValue({
      data: { result: { gateway_log_storage_mode: "raw_050" } },
    });
    post.mockResolvedValue({ data: { status: true } });
    renderTab();
    await waitFor(() => expect(get).toHaveBeenCalled());
    openSelect();
    fireEvent.click(
      within(screen.getByRole("listbox")).getByText(
        "Off: do not store request logs",
      ),
    );
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "off",
      }),
    );
  });

  it.each([
    [
      "the server's reason",
      {
        statusCode: 403,
        code: "upgrade_required",
        result:
          "Paid gateway log storage modes require an active Team, Business, or Enterprise plan.",
      },
      "Paid gateway log storage modes require an active Team, Business, or Enterprise plan.",
    ],
    [
      "its own message when the server gave no answer",
      { message: "Network Error", transportCode: "ERR_NETWORK" },
      "Failed to update gateway request log storage",
    ],
  ])("shows %s once when a change is refused", async (_, error, shown) => {
    get.mockResolvedValue({
      data: { result: { gateway_log_storage_mode: "off" } },
    });
    post.mockRejectedValue(error);
    renderTab();
    const select = within(
      screen.getByTestId("gateway-log-storage-section"),
    ).getByRole("combobox");
    await waitFor(() => expect(select).toHaveTextContent("Off"));
    openSelect();
    fireEvent.click(
      within(screen.getByRole("listbox")).getByText("Raw gateway logs"),
    );
    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        [shown, { variant: "error" }],
      ]),
    );
    expect(select).toHaveTextContent("Off");
  });
});
