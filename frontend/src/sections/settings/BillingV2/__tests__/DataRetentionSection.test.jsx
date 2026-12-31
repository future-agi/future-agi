import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";

import DataRetentionSection from "../DataRetentionSection";
import BillingPageV2 from "../BillingPage";

const mockGet = vi.fn();
const mockPost = vi.fn();
let mockCanEdit = true;

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    stripe: {
      getBillingDetails: "/usage/get-billing-details/",
      updateBillingDetails: "/usage/update-billing-details/",
    },
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        billingOverview: "/usage/v2/billing-overview/",
        usageOverview: "/usage/v2/usage-overview/",
        invoices: "/usage/v2/invoices/",
        invoiceDetail: (id) => `/usage/v2/invoices/${id}/`,
        notifications: "/usage/v2/notifications/",
        budgets: "/usage/v2/budgets/",
        retention: "/usage/v2/retention/",
        retentionPreview: "/usage/v2/retention/preview/",
        retentionUpdate: "/usage/v2/retention/update/",
      },
    },
  },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockCanEdit ? 8 : 3 }),
}));

vi.mock("../BudgetManager", () => ({ default: () => null }));
vi.mock("../PaymentMethods", () => ({ default: () => null }));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const BUSINESS_RETENTION_REPLY = {
  data: {
    result: {
      plan: "business",
      included_days: 90,
      options: [90, 180, 365],
      read_only: false,
      monthly_cost_usd: 18.4,
      plan_minimum_usd: 150,
      counts_toward_minimum: true,
      gateway_log_storage_mode: "off",
      gateway_log_storage: {
        mode: "off",
        usd_per_gb: 0,
        measured: true,
        gb_month: 14,
        monthly_cost_usd: 0,
      },
      data_types: [
        {
          data_type: "traces",
          days: 90,
          included_days: 90,
          options: [90, 180, 365],
          read_only: false,
          extension_usd_per_gb_month: 0.2,
          stored_gb: 50,
          pending_change: null,
        },
        {
          data_type: "gateway_logs",
          days: 90,
          included_days: 90,
          options: [90, 180, 365],
          read_only: false,
          extension_usd_per_gb_month: 0.2,
          stored_gb: 14,
          pending_change: null,
        },
        {
          data_type: "eval_results",
          days: 180,
          included_days: 90,
          options: [90, 180, 365],
          read_only: false,
          extension_usd_per_gb_month: 0.2,
          pending_change: null,
        },
        {
          data_type: "simulation_recordings",
          days: 90,
          included_days: 90,
          options: [90, 180, 365],
          read_only: false,
          extension_usd_per_gb_month: 0.2,
          pending_change: null,
        },
      ],
    },
  },
};

function renderWithQuery(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("DataRetentionSection & RetentionChangeDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCanEdit = true;
    mockGet.mockImplementation((url) => {
      if (url.includes("/usage/v2/retention/")) {
        return Promise.resolve(BUSINESS_RETENTION_REPLY);
      }
      return Promise.resolve({ data: { result: {} } });
    });
    mockPost.mockResolvedValue({ data: { result: {} } });
  });

  it("renders the calm 4-row table with zero inline radios and API-driven footer", async () => {
    renderWithQuery(<DataRetentionSection plan="business" />);

    const section = await screen.findByTestId("data-retention-section");
    expect(section).toHaveTextContent("Data retention & log storage");
    expect(section).toHaveTextContent("Included on Business: 90 days");

    expect(screen.getByTestId("retention-row-traces")).toHaveTextContent(
      "Traces & spans",
    );
    expect(screen.getByTestId("retention-row-gateway_logs")).toHaveTextContent(
      "Off · $0",
    );
    expect(screen.getByTestId("retention-row-eval_results")).toHaveTextContent(
      "180 days",
    );
    expect(
      screen.getByTestId("retention-row-simulation_recordings"),
    ).toHaveTextContent("Simulation recordings");

    // Zero cluttered radios in the table
    expect(section.querySelectorAll('input[type="radio"]')).toHaveLength(0);

    expect(screen.getByTestId("retention-footer-summary")).toHaveTextContent(
      "Extra retention, estimated for a full month: $18.40 · counts toward your $150.00 usage minimum",
    );
  });

  it("omits the dollar footer when the server does not return extra_retention_monthly_usd (zero fake money)", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          plan: "team",
          included_days: 30,
          data_types: [{ data_type: "traces" }],
        },
      },
    });
    renderWithQuery(<DataRetentionSection plan="team" />);

    await screen.findByTestId("retention-row-traces");
    expect(screen.queryByTestId("retention-footer-summary")).toBeNull();
  });

  it("keeps Developer rows read-only when server marks them read-only or omits editable gateway modes, and hides Change buttons for non-admins", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          plan: "developer",
          included_days: 14,
          read_only: true,
          data_types: [{ data_type: "traces" }, { data_type: "gateway_logs" }],
        },
      },
    });
    renderWithQuery(<DataRetentionSection plan="developer" />);

    const tracesRow = await screen.findByTestId("retention-row-traces");
    expect(tracesRow).toHaveTextContent("14 days");
    expect(tracesRow).toHaveTextContent("Fixed");
    expect(
      within(tracesRow).queryByRole("button", { name: /Change/i }),
    ).toBeNull();
    expect(screen.queryByTestId("retention-change-gateway_logs")).toBeNull();

    // Non-admin member sees no Change buttons at all
    mockCanEdit = false;
    renderWithQuery(<DataRetentionSection plan="business" />);
    await waitFor(() => {
      expect(screen.queryAllByTestId("retention-change-traces")).toHaveLength(
        0,
      );
    });
  });

  it("previews live monthly cost and extends Business trace retention to 365d via /usage/v2/retention/{preview,update}", async () => {
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "traces",
                current_days: 90,
                days: 365,
                included_days: 90,
                extra_gb_month: 210,
                monthly_usd: 42,
                rate_usd_per_gb_month: 0.2,
                counts_toward_minimum: true,
                cap_headroom_usd: 408,
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-traces"));

    const dialog = await screen.findByTestId("retention-change-dialog");
    expect(within(dialog).getByTestId("retention-window-90")).toBeEnabled();
    expect(within(dialog).getByTestId("retention-window-180")).toBeEnabled();
    expect(within(dialog).getByTestId("retention-window-365")).toBeEnabled();
    // Opening the Business dialog must never send a stale 30-day preview.
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByTestId("retention-window-365"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledTimes(1);
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/preview/", {
        period: expect.stringMatching(/^\d{4}-\d{2}$/),
        data_type: "traces",
        days: 365,
      });
    });

    const preview = await screen.findByTestId("retention-cost-preview");
    expect(preview).toHaveTextContent("≈ $42.00/mo");
    expect(preview).toHaveTextContent("~210 GB extra stored");
    expect(preview).toHaveTextContent("at $0.20/GB-mo");
    expect(preview).toHaveTextContent(
      "Counts toward your monthly usage minimum",
    );
    expect(preview).toHaveTextContent(
      "Leaves $408.00 headroom under your spend cap",
    );

    fireEvent.click(screen.getByTestId("retention-save-btn"));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "traces",
        days: 365,
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Traces & spans updated to 365 days",
        { variant: "success" },
      );
    });
  });

  it("enforces 7-day shortening grace warning + typed CONFIRM and sends confirm_days integer", async () => {
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "eval_results",
                current_days: 180,
                days: 90,
                extra_gb_month: 0,
                monthly_usd: 0,
                shortening: true,
                requires_confirmation: true,
                grace_days: 7,
                deletes_on: "2026-12-16",
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    // eval_results starts at 180d on Business
    fireEvent.click(await screen.findByTestId("retention-change-eval_results"));

    const dialog = await screen.findByTestId("retention-change-dialog");
    fireEvent.click(within(dialog).getByTestId("retention-window-90"));

    const warning = await screen.findByTestId("retention-shorten-warning");
    expect(warning).toHaveTextContent("7-day grace window");
    expect(warning).toHaveTextContent("Dec 16, 2026");

    const saveBtn = screen.getByTestId("retention-save-btn");
    expect(saveBtn).toBeDisabled();

    const confirmInput = screen.getByTestId("retention-confirm-input");
    fireEvent.change(confirmInput, { target: { value: "confirm" } });
    expect(saveBtn).toBeDisabled();

    fireEvent.change(confirmInput, { target: { value: "CONFIRM" } });
    expect(saveBtn).toBeEnabled();

    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "eval_results",
        days: 90,
        confirm_days: 90,
      });
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringMatching(/ will change to 90 days on Dec 16, 2026$/),
      { variant: "success" },
    );
  });

  it("names the day the server gives for a scheduled shortening", async () => {
    mockPost.mockImplementation((url) =>
      Promise.resolve({
        data: {
          result: url.includes("/retention/preview/")
            ? {
                retention: {
                  data_type: "eval_results",
                  current_days: 180,
                  days: 90,
                  monthly_usd: 0,
                  shortening: true,
                  deletes_on: "2026-12-16",
                },
              }
            : {
                changes: {
                  retention: {
                    action: "shortening_scheduled",
                    days: 90,
                    effective_on: "2026-12-17",
                  },
                },
              },
        },
      }),
    );

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-eval_results"));
    fireEvent.click(await screen.findByTestId("retention-window-90"));
    await screen.findByTestId("retention-shorten-warning");
    fireEvent.change(screen.getByTestId("retention-confirm-input"), {
      target: { value: "CONFIRM" },
    });
    fireEvent.click(screen.getByTestId("retention-save-btn"));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringMatching(/ will change to 90 days on Dec 17, 2026$/),
        { variant: "success" },
      ),
    );
  });

  it("names no headroom that the server does not know", async () => {
    mockPost.mockResolvedValue({
      data: {
        result: {
          retention: {
            data_type: "traces",
            days: 365,
            monthly_usd: 42,
            hard_cap_usd: 700,
            cap_headroom_usd: null,
          },
        },
      },
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-traces"));
    fireEvent.click(await screen.findByTestId("retention-window-365"));

    const preview = await screen.findByTestId("retention-cost-preview");
    expect(preview).toHaveTextContent("$42.00/mo");
    expect(preview).not.toHaveTextContent(/headroom|spend cap/);
  });

  it("asks for CONFIRM on a longer window when the server says it is the first one that expires data", async () => {
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "simulation_recordings",
                current_days: 90,
                days: 180,
                extra_gb_month: 0,
                monthly_usd: 0,
                shortening: true,
                requires_confirmation: true,
                grace_days: 7,
                deletes_on: "2026-12-16",
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(
      await screen.findByTestId("retention-change-simulation_recordings"),
    );
    const dialog = await screen.findByTestId("retention-change-dialog");
    fireEvent.click(within(dialog).getByTestId("retention-window-180"));

    const warning = await screen.findByTestId("retention-shorten-warning");
    expect(warning).toHaveTextContent("older than 180 days will no longer be available");
    expect(warning).toHaveTextContent("Dec 16, 2026");
    expect(dialog).not.toHaveTextContent("Starts today");

    const saveBtn = screen.getByTestId("retention-save-btn");
    expect(saveBtn).toBeDisabled();
    fireEvent.change(screen.getByTestId("retention-confirm-input"), {
      target: { value: "CONFIRM" },
    });
    expect(saveBtn).toBeEnabled();

    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "simulation_recordings",
        days: 180,
        confirm_days: 180,
      });
    });
  });

  it("lets Gateway logs pick Off ($0) or Raw (raw_050) and sends gateway_log_storage_mode only when days are unchanged", async () => {
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              gateway_log_storage: {
                gateway_log_storage_mode: "raw_050",
                current_mode: "off",
                usd_per_gb: 0.5,
                measured: true,
                gb_month: 14,
                monthly_usd: 7,
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-gateway_logs"));

    const dialog = await screen.findByTestId("retention-change-dialog");
    expect(
      within(dialog).getByRole("radiogroup", {
        name: /Gateway log storage mode/i,
      }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByTestId("gateway-log-option-off"),
    ).toHaveTextContent("$0");
    expect(
      within(dialog).getByTestId("gateway-log-option-raw_050"),
    ).toHaveTextContent("$0.50/GB");
    // It does nothing more than raw logs yet, so nobody can choose it.
    expect(
      within(dialog).queryByTestId("gateway-log-option-observe_100"),
    ).toBeNull();

    fireEvent.click(within(dialog).getByTestId("gateway-log-option-raw_050"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/preview/", {
        period: expect.stringMatching(/^\d{4}-\d{2}$/),
        gateway_log_storage_mode: "raw_050",
      });
    });

    const preview = await screen.findByTestId("retention-cost-preview");
    expect(preview).toHaveTextContent("Raw gateway logs ($0.50/GB)");
    expect(preview).toHaveTextContent("≈ $7.00/mo");

    fireEvent.click(screen.getByTestId("retention-save-btn"));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "raw_050",
      });
    });
  });

  it("keeps the mode that nobody can choose anew for a company that has it", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...BUSINESS_RETENTION_REPLY.data.result,
          gateway_log_storage_mode: "observe_100",
          gateway_log_storage_modes: [
            { key: "off", display_name: "Off" },
            { key: "raw_050", display_name: "Raw gateway logs" },
            { key: "observe_100", display_name: "Full trace and eval index" },
          ],
        },
      },
    });
    mockPost.mockResolvedValue({ data: { result: { ok: true } } });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-gateway_logs"));
    const dialog = await screen.findByTestId("retention-change-dialog");
    const saved = within(dialog).getByTestId("gateway-log-option-observe_100");
    expect(saved).toHaveTextContent("Full trace and eval index");
    expect(saved).toHaveTextContent(
      "Stores the same as Raw gateway logs at the moment. Requests are not in Observe yet.",
    );

    // Leaving it is for good, and the page says so before Save.
    const forGood =
      "You cannot choose Full trace and eval index again for now.";
    expect(within(dialog).queryByText(forGood)).toBeNull();
    fireEvent.click(within(dialog).getByTestId("gateway-log-option-raw_050"));
    expect(within(dialog).getByText(forGood)).toBeInTheDocument();
    fireEvent.click(saved);
    expect(within(dialog).queryByText(forGood)).toBeNull();

    // Other days can be saved beside it, and the mode is not touched.
    fireEvent.click(within(dialog).getByTestId("retention-window-180"));
    const saveBtn = screen.getByTestId("retention-save-btn");
    await waitFor(() => expect(saveBtn).toBeEnabled());
    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "gateway_logs",
        days: 180,
      });
    });
  });

  it("has the gateway pages read the log storage mode again after a change of it", async () => {
    mockPost.mockResolvedValue({ data: { result: { ok: true } } });
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    try {
      renderWithQuery(<DataRetentionSection plan="business" />);
      fireEvent.click(
        await screen.findByTestId("retention-change-gateway_logs"),
      );
      const dialog = await screen.findByTestId("retention-change-dialog");
      fireEvent.click(within(dialog).getByTestId("gateway-log-option-raw_050"));
      fireEvent.click(screen.getByTestId("retention-save-btn"));
      await waitFor(() =>
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: ["agentcc-gateway-config"],
        }),
      );
    } finally {
      invalidate.mockRestore();
    }
  });

  // The server keeps the change of the traces row, and its answer never comes.
  const loseTheAnswer = (error, reread) => {
    const saved = structuredClone(BUSINESS_RETENTION_REPLY);
    saved.data.result.data_types[0].days = 365;
    mockPost.mockImplementation((url) => {
      if (url.includes("preview")) return Promise.resolve({ data: {} });
      mockGet.mockImplementation(() => reread?.() ?? Promise.resolve(saved));
      return Promise.reject(error);
    });
  };
  const saveTraces365 = async () => {
    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-traces"));
    const dialog = await screen.findByTestId("retention-change-dialog");
    fireEvent.click(within(dialog).getByTestId("retention-window-365"));
    const save = screen.getByTestId("retention-save-btn");
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
  };

  it.each([
    ["whose answer was lost", { message: "Network Error" }],
    ["answered by an error of the server", { statusCode: 502 }],
  ])("shows what is saved after a change %s", async (_, error) => {
    loseTheAnswer(error);
    await saveTraces365();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "No clear answer came, so it is not certain that this was saved. The table shows what is saved now.",
        { variant: "warning" },
      ),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("retention-change-dialog")).toBeNull(),
    );
    expect(screen.getByTestId("retention-row-traces")).toHaveTextContent("365");
  });

  it("does not call the table right when it could not be read again either", async () => {
    loseTheAnswer({ message: "Network Error" }, () =>
      Promise.reject({ message: "Network Error" }),
    );
    await saveTraces365();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "No clear answer came, so it is not certain that this was saved. Reload the page to see what is saved.",
        { variant: "warning" },
      ),
    );
  });

  it("keeps the dialog open with the reason of a refused change", async () => {
    loseTheAnswer({ statusCode: 400, result: "Too many days" });
    await saveTraces365();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Too many days", {
        variant: "error",
      }),
    );
    expect(screen.getByTestId("retention-change-dialog")).toBeInTheDocument();
    expect(screen.getByTestId("retention-row-traces")).not.toHaveTextContent(
      "365",
    );
  });

  it("sends canonical simulation_recordings data_type when extending simulation recordings retention", async () => {
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "simulation_recordings",
                current_days: 90,
                days: 180,
                extra_gb_month: 10,
                monthly_usd: 2,
                rate_usd_per_gb_month: 0.2,
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(
      await screen.findByTestId("retention-change-simulation_recordings"),
    );

    const dialog = await screen.findByTestId("retention-change-dialog");
    fireEvent.click(within(dialog).getByTestId("retention-window-180"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/preview/", {
        period: expect.stringMatching(/^\d{4}-\d{2}$/),
        data_type: "simulation_recordings",
        days: 180,
      });
    });

    const saveBtn = screen.getByTestId("retention-save-btn");
    await waitFor(() => expect(saveBtn).toBeEnabled());
    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "simulation_recordings",
        days: 180,
      });
    });
  });

  it("disables Save while retention preview is loading or fails and recovers on Retry", async () => {
    let rejectPreview;
    let previewAttempt = 0;
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        previewAttempt += 1;
        if (previewAttempt === 1) {
          return new Promise((_, reject) => {
            rejectPreview = reject;
          });
        }
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "simulation_recordings",
                current_days: 90,
                days: 180,
                shortening: true,
                requires_confirmation: true,
                grace_days: 7,
                deletes_on: "2026-12-16",
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(
      await screen.findByTestId("retention-change-simulation_recordings"),
    );
    const dialog = await screen.findByTestId("retention-change-dialog");
    fireEvent.click(within(dialog).getByTestId("retention-window-180"));

    // Save stays disabled while preview is in flight.
    const saveBtn = screen.getByTestId("retention-save-btn");
    expect(saveBtn).toBeDisabled();

    // If preview fails, Save remains disabled and Retry is shown.
    rejectPreview(new Error("Preview failed"));
    const retryBtn = await screen.findByTestId("retention-preview-retry-btn");
    expect(saveBtn).toBeDisabled();

    // Retrying loads the confirmation prompt cleanly without a dead end.
    fireEvent.click(retryBtn);
    await screen.findByTestId("retention-shorten-warning");
    expect(saveBtn).toBeDisabled();
    fireEvent.change(screen.getByTestId("retention-confirm-input"), {
      target: { value: "CONFIRM" },
    });
    expect(saveBtn).toBeEnabled();
  });

  it("shows Team 30d/90d enabled and 180d/365d disabled with Business hint", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          plan: "team",
          included_days: 30,
          options: [30, 90],
          data_types: [
            {
              data_type: "traces",
              days: 30,
              included_days: 30,
              options: [30, 90],
              extension_usd_per_gb_month: 0.2,
            },
          ],
        },
      },
    });
    renderWithQuery(<DataRetentionSection plan="team" />);
    fireEvent.click(await screen.findByTestId("retention-change-traces"));

    const dialog = await screen.findByTestId("retention-change-dialog");
    expect(within(dialog).getByTestId("retention-window-30")).toBeEnabled();
    expect(within(dialog).queryByTestId("retention-window-60")).toBeNull();
    expect(within(dialog).getByTestId("retention-window-90")).toBeEnabled();
    expect(within(dialog).getByTestId("retention-window-180")).toBeDisabled();
    expect(within(dialog).getByTestId("retention-window-365")).toBeDisabled();
  });

  it("supports Enterprise custom days input when server sets allow_custom_days=true", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          plan: "enterprise",
          included_days: 365,
          options: [90, 180, 365, 730],
          allow_custom_days: true,
          data_types: [
            {
              data_type: "traces",
              days: 365,
              included_days: 365,
              options: [90, 180, 365, 730],
              allow_custom_days: true,
              extension_usd_per_gb_month: 0.1,
            },
          ],
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "traces",
                current_days: 365,
                days: 540,
                included_days: 365,
                extra_gb_month: 175,
                monthly_usd: 17.5,
                rate_usd_per_gb_month: 0.1,
                counts_toward_minimum: true,
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { ok: true } } });
    });

    renderWithQuery(<DataRetentionSection plan="enterprise" />);
    fireEvent.click(await screen.findByTestId("retention-change-traces"));

    const customInput = await screen.findByTestId(
      "retention-custom-days-input",
    );
    fireEvent.change(customInput, { target: { value: "540" } });

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/preview/", {
        period: expect.stringMatching(/^\d{4}-\d{2}$/),
        data_type: "traces",
        days: 540,
      });
    });

    const preview = await screen.findByTestId("retention-cost-preview");
    expect(preview).toHaveTextContent("≈ $17.50/mo");

    fireEvent.click(screen.getByTestId("retention-save-btn"));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "traces",
        days: 540,
      });
    });
  });

  it("hides the Change button and shows 'Not enforced' for unenforced data types", async () => {
    mockGet.mockImplementation((url) => {
      if (url.includes("/usage/v2/retention/")) {
        return Promise.resolve({
          data: {
            result: {
              ...BUSINESS_RETENTION_REPLY.data.result,
              // The server marks these two together, and counts every day of
              // an unenforced window as included: none of it is billed.
              data_types: BUSINESS_RETENTION_REPLY.data.result.data_types.map(
                (row) => {
                  const enforced = !["traces", "eval_results"].includes(
                    row.data_type,
                  );
                  return {
                    ...row,
                    enforced,
                    included_days: enforced ? row.included_days : row.days,
                    contract: false,
                    measured: true,
                    extra_gb_month: 0,
                    monthly_cost_usd: 0,
                  };
                },
              ),
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    for (const dataType of ["traces", "eval_results"]) {
      const row = await screen.findByTestId(`retention-row-${dataType}`);
      expect(row).toHaveTextContent("Not enforced");
      expect(row).not.toHaveTextContent("Extended");
      expect(within(row).queryByRole("button")).toBeNull();
    }
    // Enforced row still offers Change
    expect(
      screen.getByTestId("retention-change-gateway_logs"),
    ).toBeInTheDocument();
  });

  it("lets admins cancel a scheduled shortening from the row or dialog without confirm_days", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...BUSINESS_RETENTION_REPLY.data.result,
          data_types: BUSINESS_RETENTION_REPLY.data.result.data_types.map(
            (row) =>
              row.data_type === "traces"
                ? {
                    ...row,
                    days: 365,
                    pending_change: {
                      days: 90,
                      effective_on: "2026-12-18",
                      grace_days: 7,
                      days_left: 7,
                    },
                  }
                : row,
          ),
        },
      },
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    expect(
      await screen.findByText(/Shortening to 90d on Dec 18, 2026/),
    ).toBeInTheDocument();

    // Cancel from row button
    fireEvent.click(screen.getByTestId("retention-cancel-pending-traces"));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "traces",
        days: 365,
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Scheduled shortening cancelled",
        { variant: "success" },
      );
    });

    mockPost.mockClear();
    // Cancel from inside dialog
    fireEvent.click(screen.getByTestId("retention-change-traces"));
    const dialog = await screen.findByTestId("retention-change-dialog");
    expect(
      within(dialog).getByTestId("retention-pending-shortening-notice"),
    ).toHaveTextContent("Scheduled shortening to 90 days on Dec 18, 2026");

    fireEvent.click(
      within(dialog).getByTestId("retention-cancel-shortening-btn"),
    );
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        data_type: "traces",
        days: 365,
      });
    });
  });

  // One row as pricing_v2.retention_status sends it.
  const retentionRow = (data_type, row) => ({
    data_type,
    read_only: false,
    enforced: true,
    contract: false,
    extension_usd_per_gb_month: 0.2,
    measured: true,
    stored_gb: null,
    extra_gb_month: 0,
    monthly_cost_usd: 0,
    pending_change: null,
    ...row,
  });
  const showRetention = (result) =>
    mockGet.mockResolvedValue({
      data: {
        result: { ...BUSINESS_RETENTION_REPLY.data.result, ...result },
      },
    });

  it("offers no cancellation that the server refuses after a paid plan ended", async () => {
    const row = {
      days: 90,
      included_days: 14,
      options: [14],
      read_only: true,
      extension_usd_per_gb_month: 0,
      pending_change: {
        days: 14,
        effective_on: "2027-01-08",
        grace_days: 7,
        days_left: 7,
      },
    };
    showRetention({
      plan: "developer",
      included_days: 14,
      options: [14],
      read_only: true,
      data_types: [
        retentionRow("traces", row),
        retentionRow("gateway_logs", row),
      ],
    });

    renderWithQuery(<DataRetentionSection plan="developer" />);
    expect(
      await screen.findAllByText("Shortening to 14d on Jan 8, 2027"),
    ).toHaveLength(2);
    expect(
      screen.queryByRole("button", { name: "Cancel scheduled change" }),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("data-retention-section")).toHaveTextContent(
      "Included on Developer: 14 days",
    );
    expect(screen.getByTestId("data-retention-section")).not.toHaveTextContent(
      /earlier plan/,
    );
  });

  it("says a window the smaller plan does not offer cannot be kept", async () => {
    showRetention({
      plan: "team",
      included_days: 30,
      options: [30, 90],
      data_types: [
        retentionRow("traces", {
          days: 365,
          included_days: 30,
          options: [30, 90],
          pending_change: {
            days: 90,
            effective_on: "2027-01-08",
            grace_days: 7,
            days_left: 7,
          },
        }),
      ],
    });

    renderWithQuery(<DataRetentionSection plan="team" />);
    fireEvent.click(await screen.findByTestId("retention-change-traces"));
    expect(
      screen.queryByTestId("retention-cancel-pending-traces"),
    ).not.toBeInTheDocument();
    const notice = await screen.findByTestId(
      "retention-pending-shortening-notice",
    );
    expect(notice).toHaveTextContent(
      "Scheduled shortening to 90 days on Jan 8, 2027",
    );
    expect(notice).toHaveTextContent(
      "Your plan does not offer 365 days, so this cannot be cancelled here.",
    );
    expect(within(notice).queryByRole("button")).toBeNull();
  });

  it("states what is logged in a month, not in the whole window, beside the paid log modes", async () => {
    // One GB a day on Business: 90 GB kept, 30 GB logged a month.
    showRetention({
      gateway_log_storage: {
        mode: "off",
        usd_per_gb: 0,
        measured: true,
        gb_month: 30,
        monthly_cost_usd: 0,
      },
      data_types: [
        retentionRow("gateway_logs", {
          days: 90,
          included_days: 90,
          options: [90, 180, 365],
          stored_gb: 90,
        }),
      ],
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-gateway_logs"));
    const raw = await screen.findByTestId("gateway-log-option-raw_050");
    expect(raw).toHaveTextContent("~30 GB/mo (last 30d)");
    expect(raw).not.toHaveTextContent("90 GB");
  });

  it("says that days added to the ones agreed in a contract are extended, not included", async () => {
    // 180 days agreed on Business, 365 chosen for simulation recordings.
    const agreed = {
      days: 180,
      included_days: 180,
      options: [90, 180, 365],
    };
    showRetention({
      included_days: 180,
      contract_retention_days: 180,
      data_types: [
        retentionRow("traces", { ...agreed, enforced: false }),
        retentionRow("simulation_recordings", {
          ...agreed,
          days: 365,
          extra_gb_month: 185,
          monthly_cost_usd: 37,
        }),
      ],
    });

    renderWithQuery(<DataRetentionSection plan="business" />);

    const added = await screen.findByTestId(
      "retention-row-simulation_recordings",
    );
    expect(added).toHaveTextContent("365 days");
    expect(added).toHaveTextContent("Extended · $0.20/GB-mo");
    expect(added).not.toHaveTextContent("Included");
    expect(screen.getByTestId("retention-row-traces")).toHaveTextContent(
      "180 daysIncluded in your contract",
    );
    expect(screen.getByTestId("data-retention-section")).toHaveTextContent(
      "Included in your contract: 180 days",
    );
  });

  it("heads the table with the 30 days a free organization from before the new plans keeps", async () => {
    // Migration 0044 gave it 30 days; the plan's own number stays 14.
    const developer = {
      plan: "developer",
      included_days: 14,
      options: [14],
      read_only: true,
    };
    const kept = {
      days: 30,
      included_days: 30,
      options: [14, 30],
      read_only: true,
    };
    showRetention({
      ...developer,
      data_types: [
        retentionRow("traces", { ...kept, enforced: false }),
        retentionRow("gateway_logs", kept),
      ],
    });
    const { unmount } = renderWithQuery(
      <DataRetentionSection plan="developer" />,
    );
    await screen.findByTestId("retention-row-gateway_logs");
    expect(screen.getByTestId("data-retention-section")).toHaveTextContent(
      "Included on Developer: 14 days · You keep 30 days from your earlier plan",
    );
    unmount();

    // A type that is not enforced counts the 90 days it still keeps as
    // included. That is not what Developer includes.
    showRetention({
      ...developer,
      data_types: [
        retentionRow("traces", {
          ...kept,
          days: 90,
          included_days: 90,
          enforced: false,
        }),
        retentionRow("gateway_logs", {
          ...kept,
          days: 14,
          included_days: 14,
          options: [14],
        }),
      ],
    });
    renderWithQuery(<DataRetentionSection plan="developer" />);
    await screen.findByTestId("retention-row-gateway_logs");
    expect(screen.getByTestId("data-retention-section")).toHaveTextContent(
      "Included on Developer: 14 days",
    );
    expect(screen.getByTestId("data-retention-section")).not.toHaveTextContent(
      /earlier plan/,
    );
  });

  it("displays separate exact lines and combined $18.01/mo (never $18.009999999999998) when changing window + gateway mode", async () => {
    mockPost.mockImplementation((url) => {
      if (url.includes("/retention/preview/")) {
        return Promise.resolve({
          data: {
            result: {
              retention: {
                data_type: "gateway_logs",
                days: 180,
                monthly_usd: 12.34,
                rate_usd_per_gb_month: 0.2,
                hard_cap_usd: 500,
                cap_headroom_usd: -20,
              },
              gateway_log_storage: {
                gateway_log_storage_mode: "raw_050",
                monthly_usd: 5.67,
                usd_per_gb: 0.5,
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    fireEvent.click(await screen.findByTestId("retention-change-gateway_logs"));
    const dialog = await screen.findByTestId("retention-change-dialog");
    fireEvent.click(within(dialog).getByTestId("gateway-log-option-raw_050"));
    fireEvent.click(within(dialog).getByTestId("retention-window-180"));

    const preview = await screen.findByTestId("retention-cost-preview");
    await waitFor(() => {
      expect(
        within(preview).getByTestId("retention-preview-line"),
      ).toHaveTextContent("≈ $12.34/mo at $0.20/GB-mo");
      expect(
        within(preview).getByTestId("gateway-log-preview-line"),
      ).toHaveTextContent("≈ $5.67/mo");
      expect(
        within(preview).getByTestId("retention-combined-preview-line"),
      ).toHaveTextContent("Combined estimate: ≈ $18.01/mo");
    });
    expect(preview.textContent).not.toContain("18.009999999999998");
    expect(
      within(preview).getByTestId("retention-cap-headroom"),
    ).toHaveTextContent("This exceeds your $500.00 spend cap by $20.00.");
    expect(preview.textContent).not.toContain("-$20.00 headroom");
  });

  it("shows '— (Unmeasured)' instead of '$0.00' when cost_complete is false and separates gateway log storage cost", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...BUSINESS_RETENTION_REPLY.data.result,
          monthly_cost_usd: 0,
          cost_complete: false,
          gateway_log_storage: {
            mode: "observe_100",
            usd_per_gb: 1.0,
            measured: true,
            gb_month: 14,
            monthly_cost_usd: 14,
          },
          data_types: BUSINESS_RETENTION_REPLY.data.result.data_types.map(
            (row) =>
              row.data_type === "traces"
                ? {
                    ...row,
                    days: 365,
                    measured: false,
                    stored_gb: null,
                    extra_gb_month: null,
                    monthly_cost_usd: null,
                  }
                : { ...row, measured: true, monthly_cost_usd: 0 },
          ),
        },
      },
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    const footer = await screen.findByTestId("retention-footer-summary");
    expect(
      within(footer).getByTestId("retention-footer-extra-cost"),
    ).toHaveTextContent(
      "Extra retention, estimated for a full month: — (Unmeasured)",
    );
    expect(
      within(footer).getByTestId("retention-footer-extra-cost").textContent,
    ).not.toContain("$0.00");
    expect(
      within(footer).getByTestId("retention-footer-gateway-log-cost"),
    ).toHaveTextContent(
      "Gateway log storage, estimated for a full month: $14.00",
    );
  });

  it("shows '$0.00' (not 'Unmeasured') when cost_complete is true and monthly_cost_usd is 0", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...BUSINESS_RETENTION_REPLY.data.result,
          monthly_cost_usd: 0,
          cost_complete: true,
          data_types: BUSINESS_RETENTION_REPLY.data.result.data_types.map(
            (row) =>
              row.data_type === "traces"
                ? {
                    ...row,
                    days: 365,
                    measured: false,
                    monthly_cost_usd: null,
                  }
                : { ...row, measured: true, monthly_cost_usd: 0 },
          ),
        },
      },
    });

    renderWithQuery(<DataRetentionSection plan="business" />);
    const footer = await screen.findByTestId("retention-footer-summary");
    const extraCost = within(footer).getByTestId("retention-footer-extra-cost");
    expect(extraCost).toHaveTextContent(
      "Extra retention, estimated for a full month: $0.00",
    );
    expect(extraCost.textContent).not.toContain("Unmeasured");
  });

  it("keeps Team org with is_v2_subscription=false (Startup contract) read-only and maps startup alias to Team", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          plan: "startup",
          included_days: 30,
          is_v2_subscription: false,
          read_only_reason: "Included in Startup Program",
          data_types: [
            {
              data_type: "traces",
              days: 30,
              included_days: 30,
              options: [30, 90],
            },
          ],
        },
      },
    });

    renderWithQuery(<DataRetentionSection plan="startup" />);
    const section = await screen.findByTestId("data-retention-section");
    expect(section).toHaveTextContent("Included on Team: 30 days");
    const row = screen.getByTestId("retention-row-traces");
    expect(row).toHaveTextContent("Included in Startup Program");
    expect(within(row).queryByTestId("retention-change-traces")).toBeNull();
  });

  it("renders null on 404 from /usage/v2/retention/ and ErrorState with Retry on 500", async () => {
    mockGet.mockRejectedValueOnce({ response: { status: 404 } });
    const { unmount } = renderWithQuery(
      <DataRetentionSection plan="business" />,
    );
    await waitFor(() => {
      expect(screen.queryByTestId("data-retention-section")).toBeNull();
    });
    unmount();

    mockGet.mockRejectedValueOnce({ response: { status: 500 } });
    renderWithQuery(<DataRetentionSection plan="business" />);
    expect(
      await screen.findByText(
        "Unable to load your current data retention settings",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Retry/i })).toBeInTheDocument();
  });
});

describe("BillingPageV2 DataRetentionSection integration", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCanEdit = true;
  });

  it("renders DataRetentionSection inside BillingPageV2 using the org plan from billing overview", async () => {
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview")) {
        return Promise.resolve({
          data: {
            result: {
              plan: "business",
              total: 150,
              line_items: [{ description: "Business minimum", amount: 150 }],
            },
          },
        });
      }
      if (url.includes("retention")) {
        return Promise.resolve(BUSINESS_RETENTION_REPLY);
      }
      if (url.includes("invoices")) {
        return Promise.resolve({ data: { result: { invoices: [] } } });
      }
      if (url.includes("notifications")) {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<BillingPageV2 />);
    const section = await screen.findByTestId("data-retention-section");
    expect(section).toBeInTheDocument();
    expect(
      within(section).getByText(/Included on Business: 90 days/),
    ).toBeInTheDocument();
  });
});
