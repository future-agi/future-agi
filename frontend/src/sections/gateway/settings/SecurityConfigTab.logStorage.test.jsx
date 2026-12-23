import React from "react";
import { enqueueSnackbar } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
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

const renderTab = (props) =>
  render(
    <SecurityConfigTab
      privacy={{}}
      onPrivacyChange={vi.fn()}
      onIpAclChange={vi.fn()}
      onToolPolicyChange={vi.fn()}
      {...props}
    />,
  );

const storageSelect = () =>
  within(screen.getByTestId("gateway-log-storage-section")).getByRole(
    "combobox",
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
    enqueueSnackbar.mockClear();
  });

  it("shows the mode in force, not the retention reply's default", async () => {
    get.mockResolvedValue({
      data: { result: { gateway_log_storage_mode: "off" } },
    });
    renderTab({ effectiveLogStorageMode: "raw_050" });
    await waitFor(() =>
      expect(storageSelect()).toHaveTextContent("Raw gateway logs"),
    );
    expect(get).not.toHaveBeenCalledWith("/usage/v2/retention/");
  });

  it("names no mode while the mode in force is unknown", async () => {
    get.mockRejectedValue({ statusCode: 500 });
    renderTab();
    await waitFor(() => expect(get).toHaveBeenCalled());
    for (const label of ["Raw gateway logs", "Off", "Full Observe traces"]) {
      expect(storageSelect()).not.toHaveTextContent(label);
    }
  });

  it("does not show the retention reply's Off while the mode in force is unknown", async () => {
    get.mockResolvedValue({
      data: { result: { gateway_log_storage_mode: "off" } },
    });
    renderTab();
    await waitFor(() => expect(get).toHaveBeenCalled());
    await act(async () => {});
    expect(storageSelect()).not.toHaveTextContent("Off");
  });

  it("reads the mode in force again after a save", async () => {
    post.mockResolvedValue({ data: { status: true } });
    const onLogStorageSaved = vi.fn();
    renderTab({ effectiveLogStorageMode: "raw_050", onLogStorageSaved });
    openSelect();
    fireEvent.click(
      within(screen.getByRole("listbox")).getByText(
        "Off: do not store request logs",
      ),
    );
    await waitFor(() => expect(onLogStorageSaved).toHaveBeenCalledTimes(1));
  });

  it("keeps the mode and says why when the server refuses a change", async () => {
    const reason =
      "Paid gateway log storage modes require an active Team or Business plan.";
    post.mockRejectedValue({ statusCode: 400, result: reason });
    renderTab({ effectiveLogStorageMode: "off" });
    openSelect();
    fireEvent.click(
      within(screen.getByRole("listbox")).getByText("Raw gateway logs"),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(reason, {
        variant: "error",
      }),
    );
    expect(storageSelect()).toHaveTextContent("Off: do not store request logs");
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
});
