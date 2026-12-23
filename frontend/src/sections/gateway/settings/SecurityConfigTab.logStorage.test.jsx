import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import SecurityConfigTab from "./SecurityConfigTab";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";

const { get, post, access } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  access: { level: 8 },
}));
// `get` answers the gateway config read alone: the tab reads other things too.
vi.mock("src/utils/axios", () => ({
  default: {
    get: (url) =>
      url === "/agentcc/gateways/gw-1/config/"
        ? get(url)
        : Promise.reject(new Error("not part of this test")),
    post,
  },
  endpoints: {
    gateway: { config: (id) => `/agentcc/gateways/${id}/config/` },
    settings: { v2: { retentionUpdate: "/usage/v2/retention/update/" } },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: access.level }),
}));

// As the editor renders the tab: with the gateway config it reads.
function Tab() {
  return (
    <SecurityConfigTab
      privacy={{}}
      onPrivacyChange={vi.fn()}
      onIpAclChange={vi.fn()}
      onToolPolicyChange={vi.fn()}
      gatewayConfigQuery={useGatewayConfig("gw-1")}
    />
  );
}

const applied = (mode, logging = { request_logging: mode !== "off" }) => ({
  data: { result: { gateway_log_storage_mode: mode, logging } },
});
const section = () => within(screen.getByTestId("gateway-log-storage-section"));
const select = () => section().getByRole("combobox");
const choose = (label) => {
  fireEvent.mouseDown(select());
  fireEvent.click(within(screen.getByRole("listbox")).getByText(label));
};
const OFF = "Off: do not store request logs";

describe("SecurityConfigTab gateway request log storage", () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
    enqueueSnackbar.mockReset();
    access.level = 8;
  });

  it("offers only the storage modes the retention API accepts", async () => {
    get.mockResolvedValue(applied("raw_050"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    fireEvent.mouseDown(select());
    const values = within(screen.getByRole("listbox"))
      .getAllByRole("option")
      .map((option) => option.getAttribute("data-value"));
    expect(values).toEqual(["off", "raw_050", "observe_100"]);
  });

  it("shows an aliased saved mode under its canonical option", async () => {
    get.mockResolvedValue(applied("indexed"));
    render(<Tab />);
    await waitFor(() =>
      expect(select()).toHaveTextContent("Full Observe traces"),
    );
  });

  it("shows no mode and takes no choice before the config is read", () => {
    get.mockReturnValue(new Promise(() => {}));
    render(<Tab />);
    expect(select()).toHaveAttribute("aria-disabled", "true");
    expect(select()).not.toHaveTextContent("Raw gateway logs");
  });

  it("shows Off when it is applied and turns storage on", async () => {
    get.mockResolvedValueOnce(applied("off"));
    get.mockResolvedValue(applied("raw_050"));
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    choose("Raw gateway logs");
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "raw_050",
      }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Gateway request log storage updated",
        { variant: "success" },
      ),
    );
    // Read again, so the box and the banners follow what is applied.
    expect(get).toHaveBeenCalledTimes(2);
    expect(select()).toHaveTextContent("Raw gateway logs");
  });

  it("goes back to the applied mode when the save fails", async () => {
    get.mockResolvedValue(applied("raw_050"));
    post.mockRejectedValue(new Error("refused"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    choose(OFF);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to update gateway request log storage",
        { variant: "error" },
      ),
    );
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
  });

  it.each([
    ["the read fails", () => Promise.reject(new Error("unavailable"))],
    ["the config names no mode", async () => ({ data: { result: {} } })],
  ])("says so when %s, and reads again on request", async (_, answer) => {
    get.mockImplementationOnce(answer);
    get.mockResolvedValue(applied("off"));
    render(<Tab />);
    expect(
      await section().findByText("The log storage mode could not be read."),
    ).toBeInTheDocument();
    expect(section().queryByRole("combobox")).toBeNull();
    fireEvent.click(section().getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
  });

  it("says when the gateway itself logs nothing", async () => {
    get.mockResolvedValue(applied("raw_050", { request_logging: false }));
    render(<Tab />);
    expect(
      await section().findByText(/This gateway does not log requests/),
    ).toBeInTheDocument();
  });

  it("does not let a member change the mode", async () => {
    access.level = 3;
    get.mockResolvedValue(applied("off"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    expect(select()).toHaveAttribute("aria-disabled", "true");
  });
});
