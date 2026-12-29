import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PricingPage from "../PricingPage";
import { ASK_AGAIN_AFTER_MS } from "../exactCharge";

// A customer who pays by the month changes to yearly payment. All amounts here
// are made up.

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: (...args) => mockPut(...args),
  },
  endpoints: {
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const PREVIEW = "/usage/v2/plan/preview/";
const CHANGE = "/usage/v2/upgrade-to-payg/";
const REQUEST = { plan: "team", billing_interval: "annual" };

const catalogPlan = (key, rank, monthly) => ({
  key,
  display_name: key[0].toUpperCase() + key.slice(1),
  rank,
  self_serve: true,
  monthly_usd: monthly,
  annual_usd: monthly * 10,
  annual_monthly_equivalent_usd: (monthly * 10) / 12,
  retention: { included_days: 1, windows: [1], contract: false },
});

const PLANS = [
  catalogPlan("developer", 0, 0),
  catalogPlan("team", 1, 11),
  catalogPlan("business", 2, 22),
];

const plansReply = (changes = {}) => ({
  data: {
    result: {
      current_plan: "team",
      plan_v2: "team",
      billing_interval: "monthly",
      plan_minimum_usd: 11,
      pending_cancel: false,
      allow_plan_change: true,
      allow_self_serve_addons: true,
      pricing_v2: { version: 2, currency: "usd", plans: PLANS, addons: [] },
      tiers: PLANS.map((plan) => ({
        key: plan.key,
        display_name: plan.display_name,
        platform_fee_monthly: plan.monthly_usd,
        is_current: plan.key === "team",
        features: {},
      })),
      addons: [],
      pricing: {},
      ...changes,
    },
  },
});

// What the server answers for a company that has the Team plan without paying
// for it by card: the same plan and period as for one that does.
const withoutSubscription = ({ price = 0, ...contract }) => ({
  plan_display_name: contract.plan_display_name,
  billing_interval: contract.billing_cadence,
  billing_cadence: contract.billing_cadence,
  payment_rail: contract.payment_rail,
  plan_minimum_usd: 0,
  addon_fees_usd: 0,
  custom_limits: {},
  custom_contract: {
    active: true,
    status: "active",
    contract_price_usd: price,
    contract_start_date: "2026-12-01",
    contract_end_date: "2027-12-01",
    next_invoice_date: null,
    custom_limits: {},
    allow_self_serve_addons: true,
    allow_plan_change: true,
    recent_invoices: [],
    ...contract,
  },
  scoped_credits: {
    total_remaining_usd: 0,
    total_monthly_usd: 0,
    grants: [],
  },
});

const STARTUP_PLAN = withoutSubscription({
  plan_key: "startup",
  plan_display_name: "Startup Plan",
  billing_cadence: "monthly",
  payment_rail: "comped",
});
const CONTRACT = {
  plan_key: "team",
  plan_display_name: "Team, contract",
  payment_rail: "mercury_bank_transfer",
  price: 33,
};

const preview = (changes = {}) => ({
  data: {
    result: {
      preview_source: "stripe",
      estimated_charge_today_usd: 98.76,
      recurring_usd: 110,
      billing_interval: "annual",
      service_period_start: "2026-12-24",
      next_charge_date: "2027-01-01",
      ...changes,
    },
  },
});

let previewAnswer;
let changeAnswer;
let client;

async function renderPage(changes) {
  mockGet.mockImplementation((url) =>
    Promise.resolve(
      url === "/usage/v2/plans-and-addons/"
        ? plansReply(changes)
        : { data: { result: null } },
    ),
  );
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PricingPage />
    </QueryClientProvider>,
  );
  return screen.findByTestId("v2-plan-card-team");
}

const yearlySwitch = () =>
  within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox");
const showYearlyPrices = () => fireEvent.click(yearlySwitch());
const showMonthlyPrices = showYearlyPrices;

async function openWindow() {
  const card = await renderPage();
  showYearlyPrices();
  fireEvent.click(
    within(card).getByRole("button", { name: "Change to yearly payment" }),
  );
  return screen.findByRole("dialog");
}

const confirmButton = (dialog) =>
  within(dialog).getByRole("button", { name: "Change to yearly payment" });

const callsTo = (url) => mockPost.mock.calls.filter(([to]) => to === url);

describe("PricingPage, from monthly to yearly payment", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    previewAnswer = () => Promise.resolve(preview());
    changeAnswer = () =>
      Promise.resolve({
        data: { result: { action: "upgraded", billing_interval: "annual" } },
      });
    mockPost.mockImplementation((url) =>
      url === PREVIEW ? previewAnswer() : changeAnswer(),
    );
  });
  afterEach(() => {
    sessionStorage.clear();
    window.history.replaceState({}, "", "/");
  });

  it("shows the amount before anything is changed, then changes the payment", async () => {
    const dialog = await openWindow();

    const charge = await within(dialog).findByTestId("exact-charge");
    expect(charge).toHaveTextContent("Charged now$98.76");
    expect(charge).toHaveTextContent(
      "On January 1, 2027, then every year (list price, before discounts, credit and tax)$110",
    );
    expect(callsTo(PREVIEW)).toEqual([[PREVIEW, REQUEST]]);
    expect(callsTo(CHANGE)).toEqual([]);

    fireEvent.click(confirmButton(dialog));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "You now pay for Team by the year. The first yearly payment is on January 1, 2027.",
        { variant: "success" },
      ),
    );
    expect(callsTo(CHANGE)).toEqual([[CHANGE, REQUEST]]);
  });

  it.each([
    ["on the free Startup Plan", STARTUP_PLAN],
    [
      "on the free Startup Plan without a contract",
      { ...STARTUP_PLAN, custom_contract: null },
    ],
    [
      "with a contract paid by the month",
      withoutSubscription({ ...CONTRACT, billing_cadence: "monthly" }),
    ],
    [
      "with a contract paid by the year",
      withoutSubscription({ ...CONTRACT, billing_cadence: "annual" }),
    ],
  ])("offers no change and names no payment %s", async (_name, reply) => {
    const card = await renderPage(reply);
    for (const _prices of ["shown first", "after the switch"]) {
      expect(card).not.toHaveTextContent("You pay for this plan");
      expect(
        within(card).queryByRole("button", {
          name: "Change to yearly payment",
        }),
      ).toBeNull();
      expect(
        within(card).getByRole("button", { name: "Current plan" }),
      ).toBeDisabled();
      showYearlyPrices();
    }
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("names the day of the yearly payment when nothing is charged now", async () => {
    previewAnswer = () =>
      Promise.resolve(preview({ estimated_charge_today_usd: 0 }));
    const dialog = await openWindow();

    const charge = await within(dialog).findByTestId("exact-charge");
    expect(charge).toHaveTextContent("Charged now$0");
    expect(charge).toHaveTextContent("On January 1, 2027, then every year");
    expect(charge).toHaveTextContent("Nothing is charged when you confirm.");
    expect(confirmButton(dialog)).toBeEnabled();
    expect(confirmButton(dialog)).toHaveAccessibleDescription(
      /On January 1, 2027/,
    );
  });

  it.each([
    ["names today, as an older server does", "2026-12-24"],
    ["names no day", null],
  ])(
    "does not let a person confirm when the server %s",
    async (_case, next_charge_date) => {
      previewAnswer = () => Promise.resolve(preview({ next_charge_date }));
      const dialog = await openWindow();

      expect(
        await within(dialog).findByText(/day of the first yearly payment/),
      ).toBeInTheDocument();
      expect(within(dialog).queryByTestId("exact-charge")).toBeNull();
      expect(confirmButton(dialog)).toBeDisabled();

      previewAnswer = () => Promise.resolve(preview());
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Try again" }),
      );
      await within(dialog).findByTestId("exact-charge");
      expect(confirmButton(dialog)).toBeEnabled();
    },
  );

  it("wants a new look when the amount changed while the window was open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const dialog = await openWindow();
      await within(dialog).findByTestId("exact-charge");

      previewAnswer = () =>
        Promise.resolve(preview({ estimated_charge_today_usd: 87.65 }));
      await act(() => vi.advanceTimersByTimeAsync(ASK_AGAIN_AFTER_MS + 1000));
      const show = await within(dialog).findByRole("button", {
        name: "Show the new amount",
      });
      expect(confirmButton(dialog)).toBeDisabled();

      fireEvent.click(show);
      expect(
        await within(dialog).findByTestId("exact-charge"),
      ).toHaveTextContent("Charged now$87.65");
      expect(confirmButton(dialog)).toBeEnabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("sends one change for a double click", async () => {
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");

    const yes = confirmButton(dialog);
    act(() => {
      yes.click();
      yes.click();
    });
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(callsTo(CHANGE)).toHaveLength(1);
  });

  it.each(["estimate_fallback", "local_estimate"])(
    "does not let a person confirm an amount that is only the server's own (%s)",
    async (source) => {
      previewAnswer = () =>
        Promise.resolve(
          preview({ preview_source: source, estimated_charge_today_usd: 0 }),
        );
      const dialog = await openWindow();

      expect(
        await within(dialog).findByText(/exact amount cannot be shown/),
      ).toBeInTheDocument();
      expect(within(dialog).queryByTestId("exact-charge")).toBeNull();
      expect(confirmButton(dialog)).toBeDisabled();

      previewAnswer = () => Promise.resolve(preview());
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Try again" }),
      );
      await within(dialog).findByTestId("exact-charge");
      expect(confirmButton(dialog)).toBeEnabled();
    },
  );

  it.each([
    ["fails", { statusCode: 500, result: "Traceback (most recent)" }],
    ["has no preview", { statusCode: 404, result: "Not found." }],
  ])(
    "does not let a person confirm when the server %s",
    async (_case, error) => {
      previewAnswer = () => Promise.reject(error);
      const dialog = await openWindow();

      expect(
        await within(dialog).findByText(/exact amount cannot be shown/),
      ).toBeInTheDocument();
      expect(dialog).not.toHaveTextContent(error.result);
      expect(confirmButton(dialog)).toBeDisabled();
    },
  );

  it("gives the server's reason when the person may not see the amount", async () => {
    previewAnswer = () =>
      Promise.reject({
        statusCode: 403,
        result: "Only a billing admin can do this.",
      });
    const dialog = await openWindow();

    expect(
      await within(dialog).findByText("Only a billing admin can do this."),
    ).toBeInTheDocument();
    expect(confirmButton(dialog)).toBeDisabled();
  });

  it("shows why the card was refused and stays open", async () => {
    changeAnswer = () =>
      Promise.reject({ statusCode: 402, result: "Your card was declined." });
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");

    fireEvent.click(confirmButton(dialog));
    expect(
      await within(dialog).findByText("Your card was declined."),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(confirmButton(dialog)).toBeEnabled();

    // The same window can be confirmed again.
    fireEvent.click(confirmButton(dialog));
    await waitFor(() => expect(callsTo(CHANGE)).toHaveLength(2));
  });

  it("offers no yearly payment for a plan that cannot be read just now", async () => {
    const card = await renderPage({ billing_data_unread: true });
    showYearlyPrices();

    expect(
      within(card).getByRole("button", { name: "Current plan" }),
    ).toBeDisabled();
    expect(
      within(card).queryByRole("button", { name: /yearly payment/ }),
    ).toBeNull();
  });

  it("closes and says why the bank asks when it wants a confirmation", async () => {
    changeAnswer = () =>
      Promise.resolve({
        data: { result: { requires_action: true, checkout_url: "#bank" } },
      });
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");

    fireEvent.click(confirmButton(dialog));
    const notice = await screen.findByTestId("bank-payment-notice");
    expect(notice).toHaveTextContent("You are not charged twice");
    expect(within(notice).getByRole("link", { hidden: true })).toHaveAttribute(
      "href",
      "#bank",
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(window.location.hash).toBe("");
    sessionStorage.clear();
  });

  describe("over the card page", () => {
    const bankNotice = () => screen.queryByTestId("bank-payment-notice");
    // There is no card yet, and then the bank asks about the payment.
    const comeBackToTheQuestionOfTheBank = async () => {
      changeAnswer = () =>
        Promise.resolve({ data: { result: { checkout_url: "#card-page" } } });
      const dialog = await openWindow();
      await within(dialog).findByTestId("exact-charge");
      fireEvent.click(confirmButton(dialog));
      await waitFor(() => expect(window.location.hash).toBe("#card-page"));
      cleanup();

      mockPut.mockResolvedValue({
        data: {
          result: {
            plan: "team",
            requires_action: true,
            checkout_url: "#bank",
          },
        },
      });
      const back = "/pricing?upgrade=success&session_id=cs_1";
      window.history.replaceState({}, "", back);
      await renderPage();
    };

    it("says why the bank asks", async () => {
      await comeBackToTheQuestionOfTheBank();

      await waitFor(() => expect(bankNotice()).toBeInTheDocument());
      expect(within(bankNotice()).getByRole("link")).toHaveAttribute(
        "href",
        "#bank",
      );
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });

    it("still knows that yearly payment was chosen, and when it is there", async () => {
      await comeBackToTheQuestionOfTheBank();
      expect(yearlySwitch()).toBeChecked();
      await waitFor(() => expect(bankNotice()).toBeInTheDocument());

      mockGet.mockResolvedValue(plansReply({ billing_interval: "annual" }));
      await act(() => client.invalidateQueries());
      await waitFor(() => expect(bankNotice()).not.toBeInTheDocument());
    });
  });

  it("does not say the payment changed while the bank waits for a confirmation", async () => {
    changeAnswer = () =>
      Promise.resolve({
        data: {
          result: {
            requires_action: true,
            checkout_url: null,
            message: "Your bank needs you to confirm this payment.",
          },
        },
      });
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");

    fireEvent.click(confirmButton(dialog));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Your bank needs you to confirm this payment.",
        { variant: "warning" },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });

  it("does not let a person send the change twice when no answer came back", async () => {
    changeAnswer = () => Promise.reject({ transportCode: "ERR_NETWORK" });
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");

    fireEvent.click(confirmButton(dialog));
    expect(
      await within(dialog).findByText(/could not find out whether/),
    ).toBeInTheDocument();
    expect(confirmButton(dialog)).toBeDisabled();
    expect(callsTo(CHANGE)).toHaveLength(1);
  });

  it("keeps 'Current plan' and says which payment the customer has", async () => {
    const card = await renderPage({ billing_interval: "annual" });
    showMonthlyPrices();

    expect(
      within(card).getByRole("button", { name: "Current plan" }),
    ).toBeDisabled();
    expect(card).toHaveTextContent("You pay for this plan by the year.");
    expect(
      within(card).queryByRole("button", { name: "Change to yearly payment" }),
    ).toBeNull();
  });

  describe("the switch of a customer who pays by the year", () => {
    const upgrade = async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "Upgrade to Business" }),
      );
      const dialog = await screen.findByRole("dialog");
      await within(dialog).findByTestId("upgrade-proration-preview");
      return dialog;
    };
    const confirm = (dialog) =>
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Confirm upgrade" }),
      );

    it("starts on yearly prices and changes the plan by the year", async () => {
      await renderPage({ billing_interval: "annual" });
      expect(yearlySwitch()).toBeChecked();

      confirm(await upgrade());
      const request = { plan: "business", billing_interval: "annual" };
      await waitFor(() =>
        expect(mockPost).toHaveBeenCalledWith(CHANGE, request),
      );
      expect(mockPost).toHaveBeenCalledWith(PREVIEW, request);
    });

    it("keeps to monthly prices once the customer has chosen them", async () => {
      await renderPage({ billing_interval: "annual" });
      showMonthlyPrices();
      await act(() => client.invalidateQueries());

      expect(yearlySwitch()).not.toBeChecked();
    });

    it("starts on monthly prices when the plan is not paid for", async () => {
      await renderPage({ billing_interval: "annual", plan_minimum_usd: 0 });
      expect(yearlySwitch()).not.toBeChecked();
    });

    it("confirms the period whose amount the window shows", async () => {
      await renderPage();
      const dialog = await upgrade();

      // Somebody else changes the plan to yearly payment meanwhile.
      mockGet.mockResolvedValue(plansReply({ billing_interval: "annual" }));
      await act(() => client.invalidateQueries());
      confirm(dialog);

      await waitFor(() => expect(callsTo(CHANGE)).toHaveLength(1));
      expect(callsTo(CHANGE)[0][1].billing_interval).toBe("monthly");
    });
  });

  it("does not offer the change on a plan that is set to end", async () => {
    const card = await renderPage({ pending_cancel: true });
    showYearlyPrices();

    expect(card).toHaveTextContent("This plan is set to end");
    expect(
      within(card).queryByRole("button", { name: "Change to yearly payment" }),
    ).toBeNull();
  });
});
