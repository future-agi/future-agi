import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();
const mockDelete = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: (...args) => mockPut(...args),
    delete: (...args) => mockDelete(...args),
  },
  endpoints: {
    settings: {
      v2: {
        billingOverview: "/usage/v2/billing-overview/",
        usageOverview: "/usage/v2/usage-overview/",
        invoices: "/usage/v2/invoices/",
        invoiceDetail: (id) => `/usage/v2/invoices/${id}/`,
        notifications: "/usage/v2/notifications/",
        budgets: "/usage/v2/budgets/",
        budgetDetail: (id) => `/usage/v2/budgets/${id}/`,
        paymentMethods: "/usage/v2/payment-methods/",
        paymentMethodSetupIntent: "/usage/v2/payment-methods/setup-intent/",
        paymentMethodDefault: (id) =>
          `/usage/v2/payment-methods/${id}/default/`,
        paymentMethodDelete: (id) => `/usage/v2/payment-methods/${id}/`,
      },
    },
  },
}));

// An organization Owner, who may use every control of the page.
const mockMember = vi.hoisted(() => ({ orgLevel: 15 }));
vi.mock("src/contexts/OrganizationContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrganization: () => mockMember,
}));

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val, compact) => `$${Number(val || 0).toFixed(compact ? 4 : 2)}`,
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({
    confirmCardSetup: vi
      .fn()
      .mockResolvedValue({ setupIntent: { status: "succeeded" } }),
  }),
}));

const MOCK_BILLING = {
  data: {
    result: {
      plan: "payg",
      period: "2026-04",
      total: 125.5,
      line_items: [
        { description: "Storage (75 GB)", amount: 50 },
        { description: "AI Credits (3,500)", amount: 15 },
        { description: "Free tier savings", amount: -10 },
      ],
    },
  },
};

const MOCK_INVOICES = {
  data: {
    result: {
      invoices: [
        {
          id: "inv-001",
          period_start: "2026-03-01",
          period_end: "2026-03-31",
          plan: "payg",
          total: 95.0,
          status: "paid",
          stripe_pdf_url: "https://stripe.com/pdf/inv-001",
        },
      ],
    },
  },
};

const MOCK_NOTIFICATIONS = {
  data: {
    result: {
      banners: [
        {
          id: "warn-ai_credits",
          type: "warning",
          message: "AI Credits at 85% of free tier",
          action: {
            label: "View details",
            url: "/settings/billing#ai_credits",
          },
        },
      ],
    },
  },
};

const MOCK_BUDGETS = {
  data: { result: { budgets: [] } },
};

const MOCK_PAYMENT_METHODS = {
  data: {
    result: [
      {
        id: "pm_123",
        brand: "Visa",
        last4: "4242",
        exp_month: 12,
        exp_year: 2028,
        is_default: true,
      },
    ],
  },
};

function renderWithQuery(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("BillingPageV2", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve(MOCK_BILLING);
      if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
      if (url.includes("notifications"))
        return Promise.resolve(MOCK_NOTIFICATIONS);
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      return Promise.reject({ response: { status: 404 } });
    });
  });

  it("should be importable", async () => {
    const module = await import("../BillingPage");
    expect(module.default).toBeDefined();
  });

  it("renders current period summary with line items", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(screen.getByText("Current Period")).toBeInTheDocument();
    });

    expect(screen.getAllByText("$125.50").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("Storage (75 GB)")).toBeInTheDocument();
  });

  it("renders alert banners from notifications API", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(
        screen.getByText("AI Credits at 85% of free tier"),
      ).toBeInTheDocument();
    });
  });

  it("renders invoice history with expandable rows", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(screen.getByText("Invoice History")).toBeInTheDocument();
    });

    // Invoice row visible
    expect(screen.getByText("Mar 1 – 31, 2026")).toBeInTheDocument();
    expect(screen.getByText("Paid")).toBeInTheDocument();
  });

  it("records the invoice link as a blocked box in session replay", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    const download = await screen.findByTitle("Download PDF");
    // Still a working link with its row hover style.
    expect(download).toHaveAttribute("href", "https://stripe.com/pdf/inv-001");
    expect(download).toHaveClass("row-hover-action");
    // Sentry Replay's block attribute and PostHog's block class, on the link
    // itself.
    expect(download).toHaveAttribute("data-sentry-block", "");
    expect(download).toHaveClass("ph-no-capture");
    // Its cell and the rest of the invoice row stay recorded.
    const blocked = "[data-sentry-block], .ph-no-capture";
    expect(download.parentElement.closest(blocked)).toBeNull();
    const period = screen.getByText("Mar 1 – 31, 2026");
    expect(period.closest(blocked)).toBeNull();
  });

  it("names an unpaid Stripe invoice Due and links to its payment page, and offers no payment on a settled one", async () => {
    const invoice = (id, status) => ({
      id,
      period_start: "2026-12-01",
      period_end: "2026-12-31",
      plan: "team",
      total: 29,
      status,
      hosted_invoice_url: `https://invoice.stripe.com/i/${id}`,
    });
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve(MOCK_BILLING);
      if (url.includes("invoices"))
        return Promise.resolve({
          data: {
            result: {
              invoices: [
                invoice("in_open", "open"),
                invoice("in_uncollectible", "uncollectible"),
                invoice("in_paid", "paid"),
                invoice("in_void", "void"),
                invoice("in_draft", "draft"),
              ],
            },
          },
        });
      if (url.includes("notifications"))
        return Promise.resolve({ data: { result: { banners: [] } } });
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      return Promise.reject({ response: { status: 404 } });
    });

    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    expect(await screen.findByText("Due")).toBeInTheDocument();
    expect(screen.getByText("Uncollectible")).toBeInTheDocument();
    expect(screen.getAllByText("Draft")).toHaveLength(1);
    const links = screen.getAllByRole("link", { name: "Pay invoice" });
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "https://invoice.stripe.com/i/in_open",
      "https://invoice.stripe.com/i/in_uncollectible",
    ]);
    // The address stays out of session replay.
    expect(links[0]).toHaveAttribute("data-sentry-block", "");
  });

  it("names no plan and no empty history when the overview and the invoices can't be loaded", async () => {
    mockGet.mockImplementation((url) => {
      if (url.includes("notifications"))
        return Promise.resolve({ data: { result: { banners: [] } } });
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      return Promise.reject({ statusCode: 400 });
    });

    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    expect(
      await screen.findByText("Current period couldn't be loaded"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Invoices couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Free plan/i)).toBeNull();
    expect(screen.queryByText("No invoices yet")).toBeNull();
  });

  it.each([
    [
      "Team plan",
      "a Team or Business plan",
      {
        plan: "team",
        plan_display_name: "Team",
        is_pricing_v2: true,
        is_v2_subscription: true,
      },
      " You then move to Developer.",
    ],
    [
      "Boost add-on",
      "an older plan's add-on",
      { plan: "boost", plan_display_name: "Boost" },
      "",
    ],
  ])("says the %s is ending for %s", async (what, _label, fields, next) => {
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve({
          data: {
            result: {
              ...MOCK_BILLING.data.result,
              ...fields,
              pending_cancel: true,
              cancel_at: null,
            },
          },
        });
      if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
      if (url.includes("notifications"))
        return Promise.resolve({ data: { result: { banners: [] } } });
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      return Promise.reject({ response: { status: 404 } });
    });

    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    expect(
      await screen.findByText(
        `Your ${what} stays active until the end of the paid period and does not renew.${next}`,
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["Team", true, { plan: "team" }],
    ["Startup Plan", true, { plan: "startup", is_custom_contract: true }],
    [
      "another contract",
      false,
      { plan: "enterprise", is_custom_contract: true },
    ],
    ["an older plan", false, { is_pricing_v2: false }],
  ])(
    "tells the budgets whether %s still records the older meters",
    async (_label, retired, fields) => {
      mockGet.mockImplementation((url) => {
        if (url.includes("billing-overview"))
          return Promise.resolve({
            data: {
              result: {
                ...MOCK_BILLING.data.result,
                is_pricing_v2: true,
                is_v2_subscription: true,
                ...fields,
              },
            },
          });
        if (url.includes("budgets"))
          return Promise.resolve({
            data: {
              result: {
                budgets: [
                  {
                    id: 1,
                    name: "Old credits budget",
                    scope: "ai_credits",
                    threshold_value: "500",
                    action: "pause",
                  },
                ],
              },
            },
          });
        if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
        if (url.includes("notifications"))
          return Promise.resolve({ data: { result: { banners: [] } } });
        if (url.includes("payment-methods"))
          return Promise.resolve(MOCK_PAYMENT_METHODS);
        return Promise.reject({ response: { status: 404 } });
      });

      const { default: BillingPageV2 } = await import("../BillingPage");
      renderWithQuery(<BillingPageV2 />);

      expect(await screen.findByText("Old credits budget")).toBeInTheDocument();
      expect(
        screen.queryAllByText(/no longer tracks usage on your plan/),
      ).toHaveLength(retired ? 1 : 0);
    },
  );

  it.each([
    ["a new free organization", false, { plan: "free" }],
    [
      "the free plan from before",
      true,
      { plan: "free", keeps_old_free_plan: true },
    ],
    ["the Startup Plan", true, { plan: "startup", is_custom_contract: true }],
  ])(
    "offers budgets on the older meters where they count: %s",
    async (_label, offered, fields) => {
      mockGet.mockImplementation((url) => {
        if (url.includes("billing-overview"))
          return Promise.resolve({
            data: {
              result: {
                ...MOCK_BILLING.data.result,
                is_pricing_v2: true,
                is_v2_subscription: false,
                ...fields,
              },
            },
          });
        if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
        if (url.includes("notifications"))
          return Promise.resolve({ data: { result: { banners: [] } } });
        if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
        if (url.includes("payment-methods"))
          return Promise.resolve(MOCK_PAYMENT_METHODS);
        return Promise.reject({ response: { status: 404 } });
      });

      const { default: BillingPageV2 } = await import("../BillingPage");
      renderWithQuery(<BillingPageV2 />);

      fireEvent.click(
        await screen.findByRole("button", { name: "Add Budget" }),
      );
      const dialog = within(await screen.findByRole("dialog"));
      expect(dialog.getAllByRole("combobox")[0].textContent).toBe(
        offered ? "AI Credits" : "Gateway Requests",
      );
    },
  );

  it("renders payment methods section with card details", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(screen.getByText(/Payment Methods/i)).toBeInTheDocument();
    });

    expect(screen.getByText("Visa •••• 4242")).toBeInTheDocument();
    expect(screen.getByText("Default")).toBeInTheDocument();
  });

  it("renders budget manager section", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(screen.getByText(/Usage Budgets/i)).toBeInTheDocument();
    });

    expect(screen.getByText("Add Budget")).toBeInTheDocument();
  });

  it("shows the plan price the billing overview sends from the catalog", async () => {
    const overview = (fields) => (url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve({
          data: { result: { ...MOCK_BILLING.data.result, ...fields } },
        });
      if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
      if (url.includes("notifications"))
        return Promise.resolve({ data: { result: { banners: [] } } });
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      return Promise.reject({ response: { status: 404 } });
    };
    // The catalog Team price changed from $29 to $49.
    mockGet.mockImplementation(
      overview({
        plan: "team",
        plan_display_name: "Team",
        billing_interval: "monthly",
        plan_fee_interval_usd: 49,
      }),
    );
    const { default: BillingPageV2 } = await import("../BillingPage");
    const { unmount } = renderWithQuery(<BillingPageV2 />);

    expect(await screen.findByTestId("billing-plan-price")).toHaveTextContent(
      "Team plan: $49.00/mo, includes $49.00 of platform usage each month",
    );
    expect(screen.queryByText(/\$29\.00/)).not.toBeInTheDocument();
    unmount();

    // Billed yearly: the catalog's yearly price.
    mockGet.mockImplementation(
      overview({
        plan: "team",
        plan_display_name: "Team",
        billing_interval: "annual",
        plan_fee_interval_usd: 312,
      }),
    );
    const annual = renderWithQuery(<BillingPageV2 />);
    expect(await screen.findByTestId("billing-plan-price")).toHaveTextContent(
      "Team plan: $312.00/yr",
    );
    annual.unmount();

    // No catalog price (legacy plan): no plan price line at all.
    mockGet.mockImplementation(overview({ plan: "payg" }));
    const legacy = renderWithQuery(<BillingPageV2 />);
    await screen.findByText("Current Period");
    expect(screen.queryByTestId("billing-plan-price")).not.toBeInTheDocument();
    legacy.unmount();

    // A contract on Team sets its own price: no Team list price shown.
    mockGet.mockImplementation(
      overview({
        plan: "team",
        plan_display_name: "Acme contract",
        billing_interval: "monthly",
        plan_fee_interval_usd: 29,
        is_custom_contract: true,
      }),
    );
    renderWithQuery(<BillingPageV2 />);
    await screen.findByText("Current Period");
    expect(screen.queryByTestId("billing-plan-price")).not.toBeInTheDocument();
  });

  it("shows free plan message when plan is free", async () => {
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve({
          data: {
            result: {
              plan: "free",
              period: "2026-04",
              total: 0,
              line_items: [],
            },
          },
        });
      if (url.includes("notifications"))
        return Promise.resolve({ data: { result: { banners: [] } } });
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve({ data: { result: { paymentMethods: [] } } });
      return Promise.reject({ response: { status: 404 } });
    });

    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(screen.getByText(/Free plan/i)).toBeInTheDocument();
    });
  });

  it("hides DataRetentionSection and CustomContractAndCreditsCard cleanly without error banners when endpoints return 404", async () => {
    const { default: BillingPageV2 } = await import("../BillingPage");
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(screen.getByText("Current Period")).toBeInTheDocument();
    });

    await waitFor(() => {
      expect(screen.queryByTestId("data-retention-section")).toBeNull();
      expect(screen.queryByTestId("billing-custom-contract-card")).toBeNull();
    });
    expect(
      screen.queryByText(
        /Unable to load your current data retention settings/i,
      ),
    ).toBeNull();
    expect(
      screen.queryByText(/Unable to load custom contract details/i),
    ).toBeNull();
  });

  it("suppresses contradicting $0 out-of-credit refusal banner when no Future AGI models are served (OME-2010)", async () => {
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview")) return Promise.resolve(MOCK_BILLING);
      if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      if (url.includes("notifications")) {
        return Promise.resolve({
          data: {
            result: {
              banners: [
                {
                  id: "managed_models_disabled",
                  type: "info",
                  message:
                    "The gateway serves no Future AGI models right now, so no credit is being spent.",
                },
                {
                  id: "out_of_credit",
                  type: "warning",
                  message:
                    "Your Future AGI credit balance is empty. The gateway refuses requests to Future AGI models until credit is added; select Add credits to top up.",
                },
              ],
            },
          },
        });
      }
      return Promise.reject({ response: { status: 404 } });
    });

    const {
      default: BillingPageV2,
      shouldShowOutOfCreditBanner,
      filterContradictingCreditBanners,
    } = await import("../BillingPage");

    expect(
      shouldShowOutOfCreditBanner({
        available_usd: 0,
        gateway_warning: "managed_models_disabled",
      }),
    ).toBe(false);
    expect(
      shouldShowOutOfCreditBanner({
        available_usd: 0,
        gateway_warning: null,
      }),
    ).toBe(true);
    expect(
      filterContradictingCreditBanners([
        {
          id: "b1",
          message:
            "The gateway serves no Future AGI models right now, so no credit is being spent.",
        },
        {
          id: "b2",
          message:
            "Your Future AGI credit balance is empty. The gateway refuses requests until credit is added.",
        },
      ]),
    ).toHaveLength(1);
    expect(
      filterContradictingCreditBanners(
        [
          {
            id: "b2",
            code: "out_of_credit",
            message:
              "Your Future AGI credit balance is empty. The gateway refuses requests until credit is added.",
          },
        ],
        { gatewayWarning: "managed_models_disabled" },
      ),
    ).toHaveLength(0);

    renderWithQuery(<BillingPageV2 />);

    await waitFor(() => {
      expect(
        screen.getByText(/no credit is being spent/i),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/gateway refuses requests/i)).toBeNull();
  });

  it("reads ?suggested_hard_cap= query param on Billing settings SpendLimitCard and saves via PUT (OME-1822)", async () => {
    window.history.replaceState(
      {},
      "",
      "/dashboard/settings/billing?suggested_hard_cap=700",
    );
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve(MOCK_BILLING);
      if (url.includes("invoices")) return Promise.resolve(MOCK_INVOICES);
      if (url.includes("notifications"))
        return Promise.resolve(MOCK_NOTIFICATIONS);
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      if (url.includes("spend-limit"))
        return Promise.resolve({
          data: { result: { hard_cap_usd: 450, alert_thresholds: [50, 80, 100] } },
        });
      if (url.includes("usage-overview"))
        return Promise.resolve({
          data: { result: { total_estimated_cost: 120 } },
        });
      return Promise.reject({ response: { status: 404 } });
    });
    mockPut.mockResolvedValue({
      data: { result: { hard_cap_usd: 700, alert_thresholds: [50, 80, 100] } },
    });

    try {
      const { default: BillingPageV2 } = await import("../BillingPage");
      renderWithQuery(<BillingPageV2 />);

      const banner = await screen.findByTestId("suggested-hard-cap-banner");
      expect(banner).toHaveTextContent(/Suggested monthly spend limit/i);
      expect(banner).toHaveTextContent(/\$700\.00/);

      const capInput = screen.getByLabelText("Monthly spend limit (USD)");
      expect(capInput).toHaveValue("700");

      fireEvent.click(
        screen.getByRole("button", { name: /Save spend limit/i }),
      );

      await waitFor(() => {
        expect(mockPut).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
          hard_cap_usd: "700",
        });
      });
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });


  it("formats raw snake_case meter keys into human-readable invoice descriptions", async () => {
    const { formatInvoiceLineDescription } = await import("../BillingPage");
    expect(
      formatInvoiceLineDescription({ description: "sandbox_vcpu_hours" }),
    ).toBe("Sandbox Compute (vCPU-hr)");
    expect(
      formatInvoiceLineDescription({ description: "observe_ingest_gb" }),
    ).toBe("Observe Trace Ingest");
    expect(
      formatInvoiceLineDescription({ description: "custom_meter_units" }),
    ).toBe("Custom Meter Units");
    expect(
      formatInvoiceLineDescription({ description: "Business Plan" }),
    ).toBe("Business Plan");
  });

  it("renders two-plan proration transitions and clean empty state when invoice plan snapshot is null", async () => {
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview"))
        return Promise.resolve(MOCK_BILLING);
      if (url === "/usage/v2/invoices/") {
        return Promise.resolve({
          data: {
            result: {
              invoices: [
                {
                  id: "inv-proration",
                  period_start: "2026-04-01",
                  period_end: "2026-04-30",
                  plan: "business",
                  plans: ["team", "business"],
                  total: 145.0,
                  status: "paid",
                },
                {
                  id: "inv-null-plan",
                  period_start: "2026-03-01",
                  period_end: "2026-03-31",
                  plan: null,
                  plans: [],
                  total: 25.0,
                  status: "paid",
                },
              ],
            },
          },
        });
      }
      if (url === "/usage/v2/invoices/inv-proration/") {
        return Promise.resolve({
          data: {
            result: {
              id: "inv-proration",
              plan: "business",
              plans: ["team", "business"],
              line_items: [
                {
                  line_type: "plan",
                  description: "Unused time on Team",
                  amount: -14.5,
                },
                {
                  line_type: "plan",
                  description: "Remaining time on Business",
                  amount: 159.5,
                },
              ],
            },
          },
        });
      }
      if (url.includes("notifications"))
        return Promise.resolve(MOCK_NOTIFICATIONS);
      if (url.includes("budgets")) return Promise.resolve(MOCK_BUDGETS);
      if (url.includes("payment-methods"))
        return Promise.resolve(MOCK_PAYMENT_METHODS);
      return Promise.reject({ response: { status: 404 } });
    });

    const { default: BillingPageV2 } = await import("../BillingPage");

    renderWithQuery(<BillingPageV2 />);

    expect(
      await screen.findByTestId("invoice-plan-inv-proration"),
    ).toHaveTextContent("Team → Business");
    expect(screen.getByTestId("invoice-plan-inv-null-plan")).toHaveTextContent(
      "—",
    );

    fireEvent.click(screen.getByTestId("invoice-plan-inv-proration"));
    expect(
      await screen.findByTestId("invoice-proration-plans-inv-proration"),
    ).toHaveTextContent("Plan transition: Team → Business");
  });

  it("formats raw meter keys into readable invoice line descriptions", async () => {
    const { formatInvoiceLineDescription } = await import("../BillingPage");
    expect(
      formatInvoiceLineDescription({ description: "sandbox_vcpu_hours" }),
    ).toBe("Sandbox Compute (vCPU-hr)");
    expect(
      formatInvoiceLineDescription({ description: "custom_meter_units" }),
    ).toBe("Custom Meter Units");
    expect(
      formatInvoiceLineDescription({
        description:
          "observability (observe_ingest_gb): 26.00 GB (2026-12-01 to 2026-12-31)",
      }),
    ).toBe("Observe Trace Ingest: 26.00 GB (2026-12-01 to 2026-12-31)");
    expect(formatInvoiceLineDescription({ description: "Business Plan" })).toBe(
      "Business Plan",
    );
    expect(formatInvoiceLineDescription({ description: "" })).toBe(
      "Usage charge",
    );
    // The invoice names RL usage by its product, not its dimension key.
    expect(
      formatInvoiceLineDescription({ description: "rl_environment_model_usd" }),
    ).toBe("RL Environments");
  });
});

describe("formatBillingPeriod", () => {
  it("formats YYYY-MM strings into month and year and guards invalid values", async () => {
    const { formatBillingPeriod } = await import("../BillingPage");
    expect(formatBillingPeriod("2026-12")).toBe("December 2026");
    expect(formatBillingPeriod("2026-04")).toBe("April 2026");
    expect(formatBillingPeriod("2026-13")).toBe("2026-13");
    expect(formatBillingPeriod("")).toBe("");
    expect(formatBillingPeriod(null)).toBe("");
  });
});
