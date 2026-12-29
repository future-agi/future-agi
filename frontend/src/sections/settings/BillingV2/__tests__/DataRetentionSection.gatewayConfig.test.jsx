import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import DataRetentionSection from "../DataRetentionSection";

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    settings: {
      v2: {
        retention: "/usage/v2/retention/",
        retentionPreview: "/usage/v2/retention/preview/",
        retentionUpdate: "/usage/v2/retention/update/",
      },
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const OFF = { key: "off", display_name: "Off", usd_per_gb: 0 };
const RAW = {
  key: "raw_050",
  display_name: "Raw gateway logs",
  usd_per_gb: 0.5,
};

/** What Cloud answers for an organization that has saved no mode here. */
function open({
  stored,
  before,
  canStoreAsBefore,
  readOnly = false,
  plan = "business",
  modes = [OFF, RAW],
  days = 90,
}) {
  mockGet.mockResolvedValue({
    data: {
      result: {
        plan,
        included_days: 90,
        options: [90, 180, 365],
        read_only: readOnly,
        gateway_log_storage_mode: "off",
        gateway_log_storage_modes: modes,
        gateway_log_storage: {
          mode: "off",
          usd_per_gb: 0,
          measured: true,
          gb_month: 14,
          monthly_cost_usd: 0,
          ...(stored === undefined ? {} : { mode_of_gateway_config: stored }),
          ...(before === undefined ? {} : { mode_from_before: before }),
          can_store_as_before: canStoreAsBefore,
        },
        data_types: ["traces", "gateway_logs"].map((data_type) => ({
          data_type,
          days,
          included_days: 90,
          options: [90, 180, 365],
          read_only: readOnly,
          pending_change: null,
        })),
      },
    },
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <DataRetentionSection plan={plan} />
    </QueryClientProvider>,
  );
  return screen.findByTestId("retention-row-gateway_logs");
}

const change = async () => {
  fireEvent.click(await screen.findByTestId("retention-change-gateway_logs"));
  return within(await screen.findByTestId("retention-change-dialog"));
};

describe("logs that the organization's gateway config stores", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPost.mockResolvedValue({ data: { result: {} } });
  });

  it("says that they are stored, and where that is set", async () => {
    const row = await open({ stored: "raw_050" });

    expect(row).toHaveTextContent(
      "Raw gateway logs · stored, set in the gateway config",
    );
    expect(within(row).queryByRole("link")).toBeNull();
    expect(screen.getByTestId("retention-row-traces")).not.toHaveTextContent(
      "gateway config",
    );
  });

  it("can switch them off in the dialog, and saves nothing else", async () => {
    await open({ stored: "raw_050" });
    const dialog = await change();

    expect(
      dialog.getByText(/gateway config of your organization stores these logs/),
    ).toBeInTheDocument();
    const raw = dialog.getByTestId("gateway-log-option-raw_050");
    expect(within(raw).getByRole("radio")).toBeChecked();
    expect(raw).toHaveTextContent("No storage price at the moment");
    expect(raw).not.toHaveTextContent("$0.50");

    fireEvent.click(dialog.getByTestId("gateway-log-option-off"));
    const save = screen.getByRole("button", { name: /^save/i });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "off",
      }),
    );
  });

  it("does not save the mode when only the days are changed", async () => {
    await open({ stored: "raw_050" });
    const dialog = await change();

    fireEvent.click(dialog.getByRole("button", { name: /180/ }));
    const save = screen.getByRole("button", { name: /^save/i });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "gateway_logs",
        days: 180,
      }),
    );
  });

  it("names a mode that the list of the server lacks", async () => {
    const row = await open({ stored: "observe_100" });
    expect(row).toHaveTextContent("Full Observe traces · stored, set in");

    const dialog = await change();
    const mode = dialog.getByTestId("gateway-log-option-observe_100");
    expect(within(mode).getByRole("radio")).toBeChecked();
  });

  it("does not call logs free that are kept longer than the plan includes", async () => {
    await open({ stored: "raw_050", days: 180 });
    const dialog = await change();

    expect(
      dialog.getByText(
        /no storage price for them at the moment. Keeping them longer than the included days is billed/,
      ),
    ).toBeInTheDocument();
    expect(dialog.queryByText(/not (part of|charged|billed)/i)).toBeNull();
    expect(
      dialog.getByText(/Alerts and webhooks for gateway requests stop too/),
    ).toBeInTheDocument();
  });

  it("leads to the setting where the row has no Change button", async () => {
    const row = await open({
      stored: "raw_050",
      plan: "developer",
      modes: [OFF],
    });

    expect(row).toHaveTextContent(
      "Raw gateway logs · stored, set in the gateway config",
    );
    expect(
      within(row).getByRole("link", { name: "gateway config" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/settings?tab=org-config&section=security&focus=log-storage",
    );
  });

  it.each([null, undefined])(
    "shows the saved mode when the server says %s",
    async (stored) => {
      expect(await open({ stored })).toHaveTextContent("Off · $0");

      const dialog = await change();
      expect(dialog.queryByText(/gateway config/)).not.toBeInTheDocument();
      const off = dialog.getByTestId("gateway-log-option-off");
      expect(within(off).getByRole("radio")).toBeChecked();
      expect(
        dialog.getByTestId("gateway-log-option-raw_050"),
      ).toHaveTextContent("$0.50/GB");
    },
  );
});

describe("logs that were stored before storage had a price", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPost.mockResolvedValue({ data: { result: {} } });
  });

  it("says that they are stored, and nothing of the gateway config", async () => {
    const row = await open({ before: "raw_050" });

    expect(row).toHaveTextContent("Raw gateway logs · stored as before");
    expect(row).not.toHaveTextContent("gateway config");
    expect(screen.getByTestId("retention-row-traces")).not.toHaveTextContent(
      "stored as before",
    );
  });

  it("can switch them off, and names no price", async () => {
    await open({ before: "raw_050" });
    const dialog = await change();

    expect(
      dialog.getByText(/^These logs are stored as before\. There is no/),
    ).toBeInTheDocument();
    expect(dialog.queryByText(/gateway config/)).toBeNull();
    const raw = dialog.getByTestId("gateway-log-option-raw_050");
    expect(within(raw).getByRole("radio")).toBeChecked();
    expect(raw).toHaveTextContent("No storage price at the moment");

    fireEvent.click(dialog.getByTestId("gateway-log-option-off"));
    const save = screen.getByRole("button", { name: /^save/i });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "off",
      }),
    );
  });

  it("says where they can be switched on again after Off", async () => {
    const row = await open({ canStoreAsBefore: true, readOnly: true });

    expect(row).toHaveTextContent(
      "Off · can be switched on again in the gateway config",
    );
    expect(within(row).getByRole("link")).toHaveTextContent("gateway config");
  });

  it("can switch them on again in the dialog, for no price", async () => {
    await open({
      canStoreAsBefore: true,
      modes: [OFF, { ...RAW, usd_per_gb: 0 }],
    });
    const dialog = await change();
    const raw = dialog.getByTestId("gateway-log-option-raw_050");
    expect(raw).toHaveTextContent("No storage price at the moment");

    fireEvent.click(raw);
    const save = screen.getByRole("button", { name: /^save/i });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "raw_050",
      }),
    );
  });

  it("renders server zero rate for any non-off mode without hardcoding raw_050", async () => {
    await open({
      canStoreAsBefore: false,
      modes: [
        OFF,
        {
          key: "custom_zero",
          display_name: "Custom zero mode",
          usd_per_gb: 0,
        },
        RAW,
      ],
    });
    const dialog = await change();
    expect(
      dialog.getByTestId("gateway-log-option-custom_zero"),
    ).toHaveTextContent("No storage price at the moment");
    expect(dialog.getByTestId("gateway-log-option-raw_050")).toHaveTextContent(
      "$0.50/GB",
    );
  });
});
