import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import PricingPage from "../PricingPage";
import { savePurchase } from "../planPurchase";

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
        invoices: "/usage/v2/invoices/",
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const INVOICE_URL = "https://invoice.example/confirm";
const ASKS = "Your bank needs you to confirm this payment.";

// Test prices, not the real ones.
const PLANS = [
  { key: "developer", display_name: "Developer", rank: 0, monthly_usd: 0 },
  { key: "team", display_name: "Team", rank: 1, monthly_usd: 10 },
  { key: "business", display_name: "Business", rank: 2, monthly_usd: 20 },
];

const plansReply = (plan) => ({
  data: {
    result: {
      current_plan: plan,
      plan_v2: plan,
      billing_interval: "monthly",
      pricing_v2: { plans: PLANS },
      tiers: PLANS.map((p) => ({
        key: p.key,
        display_name: p.display_name,
        platform_fee_monthly: p.monthly_usd,
        is_current: p.key === plan,
        features: {},
      })),
      addons: [
        {
          key: "security_pack",
          display_name: "Security Pack",
          platform_fee_monthly: 1,
          is_current: false,
          features: { purchase_enabled: true },
        },
      ],
    },
  },
});

// The plan does not change until the bank has its answer.
const waiting = (extra) => ({
  status: 200,
  data: {
    result: {
      action: "requires_action",
      requires_action: true,
      plan: "business",
      message: ASKS,
      ...extra,
    },
  },
});

// The window may ask for the amount before the add-on is added.
const answerAdd = (reply) =>
  mockPost.mockImplementation((url) =>
    Promise.resolve(
      String(url).includes("preview")
        ? {
            data: {
              result: {
                estimated_charge_today_usd: 1,
                preview_source: "stripe",
                amount_due_cents: 100,
                currency: "usd",
                proration_date: 1_760_000_000,
              },
            },
          }
        : reply,
    ),
  );

const messages = () => enqueueSnackbar.mock.calls.map(([text]) => text);

function at(search) {
  const location = {
    ...window.location,
    href: `http://localhost/pricing${search}`,
    pathname: "/pricing",
    search,
  };
  vi.stubGlobal("location", location);
  return location;
}

async function renderPlans(plan) {
  mockGet.mockResolvedValue(plansReply(plan));
  render(<PricingPage />);
  await screen.findByText("Choose your tier");
}

async function addSecurityPack() {
  fireEvent.click(screen.getByRole("button", { name: "Add Security Pack" }));
  const confirm = await screen.findByRole("button", { name: /^Add for / });
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
}

describe("a payment the bank wants confirmed", () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
    sessionStorage.clear();
  });

  const bankNotice = () => screen.queryByTestId("bank-payment-notice");
  const asksWith = (url) =>
    waitFor(() =>
      expect(
        // The window that closes still hides the page.
        within(bankNotice()).getByRole("link", { hidden: true }),
      ).toHaveAttribute("href", url),
    );

  it("shows the way to the bank again after its page was left", async () => {
    at("?upgrade=success&session_id=cs_1");
    mockPut.mockResolvedValue(waiting({ checkout_url: INVOICE_URL }));
    await renderPlans("developer");
    await asksWith(INVOICE_URL);
    expect(bankNotice()).toHaveTextContent("nothing is charged");
    cleanup();

    // Opened anew.
    at("");
    await renderPlans("developer");
    await asksWith(INVOICE_URL);
  });

  it("says nothing of the bank once the plan is there", async () => {
    savePurchase({ plan: "business", before: "developer" });
    at("?upgrade=success&session_id=cs_1");
    mockPut.mockResolvedValue(waiting({ checkout_url: INVOICE_URL }));
    await renderPlans("developer");
    await waitFor(() => expect(bankNotice()).toBeInTheDocument());
    cleanup();

    at("");
    await renderPlans("business");
    expect(bankNotice()).not.toBeInTheDocument();
    cleanup();
    // Nor when the plan is changed again.
    await renderPlans("developer");
    expect(bankNotice()).not.toBeInTheDocument();
  });

  describe("that another change has ended", () => {
    // Business was chosen on Team, and its payment was left at the bank.
    const leaveBusinessAtTheBank = async () => {
      savePurchase({ plan: "business", before: "team" });
      at("?upgrade=success&session_id=cs_1");
      mockPut.mockResolvedValue(waiting({ checkout_url: INVOICE_URL }));
      await renderPlans("team");
      await waitFor(() => expect(bankNotice()).toBeInTheDocument());
      cleanup();
      at("");
    };
    const isGoneForGood = async (plan) => {
      await waitFor(() => expect(bankNotice()).not.toBeInTheDocument());
      cleanup();
      await renderPlans(plan);
      expect(bankNotice()).not.toBeInTheDocument();
    };

    it("goes when another plan was bought instead", async () => {
      savePurchase({ plan: "business", before: "developer" });
      at("?upgrade=success&session_id=cs_1");
      mockPut.mockResolvedValue(waiting({ checkout_url: INVOICE_URL }));
      await renderPlans("developer");
      await waitFor(() => expect(bankNotice()).toBeInTheDocument());
      cleanup();
      at("");
      await renderPlans("developer");
      mockPost.mockResolvedValue({ data: { result: { plan: "team" } } });

      fireEvent.click(screen.getByRole("button", { name: "Upgrade to Team" }));
      const confirm = await screen.findByRole("button", {
        name: "Confirm upgrade",
      });
      await waitFor(() => expect(confirm).toBeEnabled());
      fireEvent.click(confirm);

      await waitFor(() =>
        expect(messages()).toContain("Plan updated successfully!"),
      );
      await isGoneForGood("developer");
    });

    it("goes when an add-on was added instead", async () => {
      await leaveBusinessAtTheBank();
      answerAdd({ data: { result: { action: "updated", plan: "team" } } });
      await renderPlans("team");
      expect(bankNotice()).toBeInTheDocument();

      await addSecurityPack();

      await isGoneForGood("team");
    });

    // Only the plan's last day is set. The payment stays open at the bank.
    it("stays when the plan was left", async () => {
      await leaveBusinessAtTheBank();
      await renderPlans("team");
      expect(bankNotice()).toBeInTheDocument();
      mockPost.mockResolvedValue({
        data: { result: { action: "cancel_scheduled" } },
      });

      fireEvent.click(
        screen.getByRole("button", { name: "Switch to Developer" }),
      );
      const confirm = await screen.findByRole("button", {
        name: "Downgrade Plan",
      });
      await waitFor(() => expect(confirm).toBeEnabled());
      fireEvent.click(confirm);

      await waitFor(() => expect(messages()).not.toEqual([]));
      expect(bankNotice()).toBeInTheDocument();
      cleanup();
      await renderPlans("team");
      expect(bankNotice()).toBeInTheDocument();
    });

    // Nothing in the plans tells: the change was refused, or made elsewhere.
    it("goes when no invoice is open any more", async () => {
      await leaveBusinessAtTheBank();
      const invoices = (status) => ({
        data: {
          result: {
            invoices: [{ id: "in_1", status, hosted_invoice_url: INVOICE_URL }],
          },
        },
      });
      const later = Date.now() + 5 * 60_000;
      vi.spyOn(Date, "now").mockImplementation(() => later);
      const openWith = async (status) => {
        mockGet.mockImplementation((url) =>
          Promise.resolve(
            url === "/usage/v2/invoices/"
              ? invoices(status)
              : plansReply("team"),
          ),
        );
        render(<PricingPage />);
        await screen.findByText("Choose your tier");
        await waitFor(() =>
          expect(mockGet).toHaveBeenCalledWith("/usage/v2/invoices/"),
        );
      };

      await openWith("open");
      expect(bankNotice()).toBeInTheDocument();
      cleanup();
      await openWith("void");
      await isGoneForGood("team");
      Date.now.mockRestore();
    });

    it("goes when a colleague has changed the plan", async () => {
      await leaveBusinessAtTheBank();

      await renderPlans("developer");

      expect(bankNotice()).not.toBeInTheDocument();
      await isGoneForGood("team");
    });
  });

  it("stays for an add-on when a colleague changed the plan before it", async () => {
    // This page was read on Team. The server answers with the plan of now.
    at("");
    answerAdd(waiting({ hosted_invoice_url: INVOICE_URL }));
    await renderPlans("team");
    await addSecurityPack();
    await asksWith(INVOICE_URL);
    expect(bankNotice()).toBeInTheDocument();
    cleanup();

    await renderPlans("business");

    expect(bankNotice()).toBeInTheDocument();
  });

  it("lets the person close the notice about an add-on", async () => {
    at("");
    answerAdd(waiting({ hosted_invoice_url: INVOICE_URL }));
    await renderPlans("business");
    await addSecurityPack();
    await asksWith(INVOICE_URL);

    // Once the window of the add-on is gone.
    fireEvent.click(
      await within(bankNotice()).findByRole("button", { name: "Close" }),
    );

    expect(bankNotice()).not.toBeInTheDocument();
    cleanup();
    await renderPlans("business");
    expect(bankNotice()).not.toBeInTheDocument();
  });

  it("says why the bank asks, and stays on the page, on return from the card page", async () => {
    const location = at("?upgrade=success&session_id=cs_1");
    mockPut.mockResolvedValue(waiting({ hosted_invoice_url: INVOICE_URL }));
    await renderPlans("developer");

    await asksWith(INVOICE_URL);
    expect(bankNotice()).toHaveTextContent(
      "Your bank wants you to confirm the payment for your plan",
    );
    expect(bankNotice()).toHaveTextContent("You are not charged twice");
    expect(location.href).not.toBe(INVOICE_URL);
    expect(messages()).toEqual([]);
  });

  it.each([
    ["is not known", () => {}],
    [
      "was chosen more than half an hour ago",
      () =>
        savePurchase({
          plan: "business",
          interval: "monthly",
          before: "team",
          savedAt: Date.now() - 31 * 60_000,
        }),
    ],
  ])(
    "says why the bank asks to a company that pays already, when the plan %s",
    async (_name, prepare) => {
      prepare();
      at("?upgrade=success&session_id=cs_1");
      // The server names the plan that runs, not the one that waits.
      mockPut.mockResolvedValue(
        waiting({ checkout_url: INVOICE_URL, plan: "team" }),
      );
      await renderPlans("team");
      await asksWith(INVOICE_URL);
      cleanup();

      // Opened anew.
      at("");
      await renderPlans("team");
      await asksWith(INVOICE_URL);
      expect(messages()).toEqual([]);
    },
  );

  it("passes on the server's message when there is no such page", async () => {
    at("?upgrade=success&session_id=cs_1");
    mockPut.mockResolvedValue(waiting({ client_secret: "x" }));
    await renderPlans("developer");

    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        [ASKS, { variant: "warning" }],
      ]),
    );
  });

  it("closes the window and says why the bank asks, for a bigger plan", async () => {
    const location = at("");
    mockPost.mockResolvedValue(waiting({ checkout_url: INVOICE_URL }));
    await renderPlans("team");
    fireEvent.click(
      screen.getByRole("button", { name: "Upgrade to Business" }),
    );
    const confirm = await screen.findByRole("button", {
      name: "Confirm upgrade",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    await asksWith(INVOICE_URL);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(location.href).not.toBe(INVOICE_URL);
    expect(messages()).toEqual([]);
  });

  it("says why the bank asks, for an add-on", async () => {
    const location = at("");
    answerAdd(waiting({ checkout_url: INVOICE_URL }));
    await renderPlans("business");
    await addSecurityPack();

    await asksWith(INVOICE_URL);
    expect(bankNotice()).toHaveTextContent(
      "Your bank wants you to confirm the payment for your add-on",
    );
    expect(location.href).not.toBe(INVOICE_URL);
    expect(messages()).toEqual([]);
  });

  it("does not call an add-on active before the payment is confirmed", async () => {
    answerAdd(waiting());
    await renderPlans("business");
    await addSecurityPack();

    await waitFor(() => expect(messages()).toEqual([ASKS]));
  });
});

describe("a plan that the company has already", () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  const chooseBusiness = async (answer) => {
    mockPost.mockImplementation((url) =>
      String(url).includes("preview")
        ? Promise.resolve({ data: { result: {} } })
        : answer(),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Upgrade to Business" }),
    );
    const confirm = await screen.findByRole("button", {
      name: "Confirm upgrade",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
  };
  const unchanged = () =>
    Promise.resolve({
      data: { result: { action: "unchanged", plan: "business" } },
    });

  // A colleague has bought it since this page was read.
  it("says so, and that nothing was charged", async () => {
    at("");
    await renderPlans("team");
    await chooseBusiness(unchanged);

    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        [
          "Your company already has this plan. You were not charged.",
          { variant: "info" },
        ],
      ]),
    );
  });

  // The first try can be the one that was charged.
  it("says nothing about a charge after a try without an answer", async () => {
    at("");
    await renderPlans("team");
    await chooseBusiness(() => Promise.reject({ statusCode: 503 }));
    await waitFor(() => expect(messages()).toHaveLength(1));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await chooseBusiness(unchanged);

    await waitFor(() => expect(messages()).toHaveLength(2));
    expect(messages().join(" ")).not.toContain("not charged");
  });

  // The page was loaded again while the first try was on its way: it can have been
  // charged since. A refusal of a later try tells nothing about it.
  it.each([
    ["", []],
    [
      ", also when another try is refused in between",
      [
        () =>
          Promise.reject({
            statusCode: 409,
            result: "Another billing change is in progress.",
          }),
      ],
    ],
  ])(
    "says nothing about a charge while an earlier try has no answer%s",
    async (_name, between) => {
      at("");
      for (const answer of [() => new Promise(() => {}), ...between]) {
        await renderPlans("team");
        await chooseBusiness(answer);
        await waitFor(() =>
          expect(
            mockPost.mock.calls.filter(([url]) => url.includes("upgrade")),
          ).not.toHaveLength(0),
        );
        cleanup();
        mockPost.mockClear();
      }
      enqueueSnackbar.mockClear();
      await renderPlans("team");
      await chooseBusiness(unchanged);

      await waitFor(() =>
        expect(messages()).toEqual(["Your company has this plan now."]),
      );
    },
  );

  it("says so again when it is asked again, as nothing was charged here", async () => {
    at("");
    await renderPlans("team");
    await chooseBusiness(unchanged);
    await waitFor(() => expect(messages()).toHaveLength(1));
    cleanup();
    await renderPlans("team");

    await chooseBusiness(unchanged);

    await waitFor(() => expect(messages()).toHaveLength(2));
    expect(messages()[1]).toBe(
      "Your company already has this plan. You were not charged.",
    );
  });

  // The page still shows the plan from before the change.
  it("says nothing about a charge after a change that went through", async () => {
    at("");
    await renderPlans("team");
    await chooseBusiness(() =>
      Promise.resolve({
        data: { result: { action: "updated", plan: "business" } },
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await chooseBusiness(unchanged);

    await waitFor(() =>
      expect(messages()).toEqual([
        "Plan updated successfully!",
        "Your company has this plan now.",
      ]),
    );
  });

  // Paid in the other tab, after the notice was closed and the page loaded again.
  it("says nothing about a charge after the bank has asked", async () => {
    at("");
    await renderPlans("team");
    await chooseBusiness(() =>
      Promise.resolve(waiting({ checkout_url: INVOICE_URL })),
    );
    const notice = await screen.findByTestId("bank-payment-notice");
    fireEvent.click(
      await within(notice).findByRole("button", { name: "Close" }),
    );
    cleanup();
    await renderPlans("team");

    await chooseBusiness(unchanged);

    await waitFor(() =>
      expect(messages()).toEqual(["Your company has this plan now."]),
    );
  });
});

describe("a payment that went through", () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("still says so on return from the card page", async () => {
    at("?upgrade=success&session_id=cs_1");
    mockPut.mockResolvedValue({
      status: 200,
      data: { result: { action: "created", plan: "team" } },
    });
    await renderPlans("team");
    await waitFor(() =>
      expect(messages()).toEqual(["Plan upgraded successfully!"]),
    );
  });

  it("names the add-on, not the plan under it, and the amount", async () => {
    answerAdd({
      data: { result: { action: "added", plan: "business" } },
    });
    await renderPlans("business");
    await addSecurityPack();
    await waitFor(() =>
      expect(messages()).toEqual([
        "Security Pack added. Charged today: $1.00.",
      ]),
    );
  });

  it("names no amount when the plan had the add-on already", async () => {
    answerAdd({
      data: { result: { action: "unchanged", plan: "business" } },
    });
    await renderPlans("business");
    await addSecurityPack();
    await waitFor(() =>
      expect(messages()).toEqual(["Your plan already has the Security Pack."]),
    );
  });

  it("passes on that nothing was changed when the card page could not be opened", async () => {
    const reason =
      "The page for your card could not be opened, so nothing was changed or charged. Please try again in a moment.";
    mockPost.mockImplementation((url) =>
      String(url).includes("preview")
        ? Promise.resolve({ data: { result: {} } })
        : Promise.reject({ statusCode: 503, result: reason }),
    );
    await renderPlans("developer");
    fireEvent.click(screen.getByRole("button", { name: "Upgrade to Team" }));
    const confirm = await screen.findByRole("button", {
      name: "Confirm upgrade",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    await waitFor(() => expect(messages()).toEqual([reason]));
  });
});
