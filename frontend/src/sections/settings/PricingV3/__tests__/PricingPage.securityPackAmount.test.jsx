import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
  onlineManager,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import PricingPage from "../PricingPage";
import { ASK_AGAIN_AFTER_MS } from "../exactCharge";

// Adding the Security Pack charges the saved payment method at once, so the
// amount comes first. All amounts here are made up.

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: vi.fn(),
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

const PREVIEW = "/usage/v2/addon/preview/";
const ADD = "/usage/v2/add-addon/";
const PLAN_PREVIEW = "/usage/v2/plan/preview/";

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

const addon = (key, name) => ({
  key,
  display_name: name,
  monthly_usd: 7,
  eligible_plans: ["business"],
  included_plans: ["enterprise"],
  features: key === "security_pack" ? ["saml_sso", "audit_logs"] : {},
});

const ADDONS = [
  addon("security_pack", "Security Pack"),
  addon("sandbox_burst", "Dedicated Warm Pool"),
];

const plansReply = (plan) => ({
  data: {
    result: {
      current_plan: plan,
      plan_v2: plan,
      billing_interval: "monthly",
      pending_cancel: false,
      allow_plan_change: true,
      allow_self_serve_addons: true,
      pricing_v2: { version: 2, currency: "usd", plans: PLANS, addons: ADDONS },
      tiers: PLANS.map((row) => ({
        key: row.key,
        display_name: row.display_name,
        platform_fee_monthly: row.monthly_usd,
        is_current: row.key === plan,
        features: {},
      })),
      addons: ADDONS.map((row) => ({
        ...row,
        platform_fee_monthly: row.monthly_usd,
        is_current: false,
        features: { eligible_plans: ["business"], purchase_enabled: true },
      })),
      pricing: {},
    },
  },
});

const amount = (changes = {}) => ({
  data: {
    result: {
      addon: "security_pack",
      preview_source: "stripe",
      estimated_charge_today_usd: 4.56,
      amount_due_cents: 456,
      currency: "usd",
      proration_date: 1797000000,
      recurring_usd: 7,
      billing_interval: "monthly",
      ...changes,
    },
  },
});

let answers;

async function renderPage(plan = "business") {
  mockGet.mockImplementation((url) =>
    Promise.resolve(
      url === "/usage/v2/plans-and-addons/"
        ? plansReply(plan)
        : { data: { result: null } },
    ),
  );
  render(
    <QueryClientProvider
      client={
        // With the app's own error handler, which shows a message by itself.
        new QueryClient({
          queryCache: new QueryCache({ onError: handleError }),
          mutationCache: new MutationCache({ onError: handleError }),
          defaultOptions: { queries: { retry: false } },
        })
      }
    >
      <PricingPage />
    </QueryClientProvider>,
  );
  await screen.findByTestId("v2-plan-card-team");
}

async function openWindow(name = "Add Security Pack") {
  fireEvent.click(screen.getByRole("button", { name }));
  return screen.findByRole("dialog");
}

const confirmButton = (dialog) =>
  within(dialog).getByRole("button", { name: /^Add for/ });

// What the page sends back is what it was told, so nothing else is charged.
const agreedTo = (cents, date) => ({
  plan: "security_pack",
  agreed_amount_cents: cents,
  agreed_currency: "usd",
  proration_date: date,
});

const callsTo = (url) => mockPost.mock.calls.filter(([to]) => to === url);
const plansReads = () =>
  mockGet.mock.calls.filter(([to]) => to === "/usage/v2/plans-and-addons/")
    .length;

const NOT_KNOWN = /It is not known whether the payment went through/;
const CHANGED = /The amount has changed since you looked at it/;

describe("PricingPage, the amount before the Security Pack is added", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    answers = {
      [PREVIEW]: () => Promise.resolve(amount()),
      [ADD]: () =>
        Promise.resolve({ data: { result: { plan: "security_pack" } } }),
    };
    mockPost.mockImplementation((url) => answers[url]());
  });

  it("shows the amount before anything is charged, then adds the pack", async () => {
    await renderPage();
    const dialog = await openWindow();

    const charge = await within(dialog).findByTestId("exact-charge");
    expect(charge).toHaveTextContent("Charged now$4.56");
    expect(charge).toHaveTextContent(
      "After that, every month (list price, before discounts and tax)$7.00",
    );
    expect(charge).toHaveTextContent(
      "Your saved payment method is charged as soon as you confirm.",
    );
    expect(callsTo(PREVIEW)).toEqual([[PREVIEW, { addon: "security_pack" }]]);
    expect(callsTo(ADD)).toEqual([]);

    fireEvent.click(confirmButton(dialog));
    await waitFor(() =>
      expect(callsTo(ADD)).toEqual([[ADD, agreedTo(456, 1797000000)]]),
    );
  });

  it("asks again when the amount has changed, and buys nothing without a new yes", async () => {
    const reason = "The amount has changed. Nothing was charged.";
    answers[ADD] = () => Promise.reject({ statusCode: 409, result: reason });
    await renderPage();
    let dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");

    answers[PREVIEW] = () =>
      Promise.resolve(
        amount({
          estimated_charge_today_usd: 6.5,
          amount_due_cents: 650,
          proration_date: 1797003600,
        }),
      );
    fireEvent.click(confirmButton(dialog));
    expect(await within(dialog).findByText(reason)).toBeInTheDocument();
    await waitFor(() =>
      expect(within(dialog).getByTestId("exact-charge")).toHaveTextContent(
        "Charged now$6.50",
      ),
    );
    expect(within(dialog).getByText(reason)).toBeInTheDocument();
    expect(within(dialog).queryByText(CHANGED)).toBeNull();
    expect(callsTo(ADD)).toHaveLength(1);
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    // Opened again, the window has no notice of the time before.
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    expect(within(dialog).queryByText(reason)).toBeNull();

    answers[ADD] = () =>
      Promise.resolve({ data: { result: { plan: "security_pack" } } });
    fireEvent.click(confirmButton(dialog));
    await waitFor(() => expect(callsTo(ADD)).toHaveLength(2));
    expect(callsTo(ADD)[1]).toEqual([ADD, agreedTo(650, 1797003600)]);
  });

  it("takes the notice away while the next yes is on its way", async () => {
    const reason = "The amount has changed. Nothing was charged.";
    answers[ADD] = () => Promise.reject({ statusCode: 409, result: reason });
    await renderPage();
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    fireEvent.click(confirmButton(dialog));
    await within(dialog).findByText(reason);
    await waitFor(() => expect(confirmButton(dialog)).toBeEnabled());

    answers[ADD] = () => new Promise(() => {});
    fireEvent.click(confirmButton(dialog));
    await waitFor(() => expect(callsTo(ADD)).toHaveLength(2));
    expect(within(dialog).queryByText(reason)).toBeNull();
  });

  it("shows a credit as no charge and sends back what the server said", async () => {
    answers[PREVIEW] = () =>
      Promise.resolve(
        amount({ estimated_charge_today_usd: 0, amount_due_cents: -120 }),
      );
    await renderPage();
    const dialog = await openWindow();
    const charge = await within(dialog).findByTestId("exact-charge");
    expect(charge).toHaveTextContent("Charged now$0.00");
    expect(charge).toHaveTextContent("Nothing is charged when you confirm.");
    fireEvent.click(confirmButton(dialog));
    await waitFor(() =>
      expect(callsTo(ADD)).toEqual([[ADD, agreedTo(-120, 1797000000)]]),
    );
  });

  it.each([
    ["is lost", {}],
    ["is a failure of the server", { statusCode: 503, result: "Unavailable." }],
  ])(
    "says that nobody knows whether it was charged when the answer to the yes %s",
    async (_case, answer) => {
      // The card was charged and the pack is on, but nobody told the page.
      answers[ADD] = () => {
        answers[PREVIEW] = () => Promise.reject({ statusCode: 503 });
        return Promise.reject(answer);
      };
      await renderPage();
      let dialog = await openWindow();
      await within(dialog).findByTestId("exact-charge");
      const reads = plansReads();
      fireEvent.click(confirmButton(dialog));

      expect(await within(dialog).findByText(NOT_KNOWN)).toBeInTheDocument();
      expect(
        await within(dialog).findByText(/The exact amount cannot be shown/),
      ).toBeInTheDocument();
      expect(confirmButton(dialog)).toBeDisabled();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      await waitFor(() => expect(plansReads()).toBeGreaterThan(reads));

      // Nor does the window say so when it is opened again.
      expect(dialog).not.toHaveTextContent(/nothing (has been|was) charged/i);
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      dialog = await openWindow();
      await within(dialog).findByText(/The exact amount cannot be shown/);
      expect(dialog).not.toHaveTextContent(/nothing (has been|was) charged/i);

      answers[PREVIEW] = () =>
        Promise.reject({
          statusCode: 400,
          result: "Your plan already has the Security Pack.",
        });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Try again" }),
      );
      await within(dialog).findByText(
        "Your plan already has the Security Pack.",
      );
      expect(callsTo(ADD)).toHaveLength(1);
    },
  );

  it("does not call an unknown outcome a failure for the Dedicated Warm Pool", async () => {
    answers[ADD] = () => Promise.reject({});
    await renderPage();
    const dialog = await openWindow("Add Dedicated Warm Pool");
    const reads = plansReads();
    fireEvent.click(confirmButton(dialog));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(enqueueSnackbar.mock.calls).toEqual([
      [expect.stringMatching(NOT_KNOWN), { variant: "warning" }],
    ]);
    await waitFor(() => expect(plansReads()).toBeGreaterThan(reads));
  });

  it("closes the window when the server refuses the purchase", async () => {
    answers[ADD] = () =>
      Promise.reject({ statusCode: 402, result: "The card was declined." });
    await renderPage();
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    fireEvent.click(confirmButton(dialog));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("card-problem-notice")).toHaveTextContent(
      "The card was declined.",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(callsTo(PREVIEW)).toHaveLength(1);
  });

  it("sends one purchase for a double click", async () => {
    await renderPage();
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    const button = confirmButton(dialog);
    // Both before the page is drawn again.
    act(() => {
      button.click();
      button.click();
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(callsTo(ADD)).toHaveLength(1);

    // The next purchase is one of its own.
    const next = await openWindow();
    await within(next).findByTestId("exact-charge");
    fireEvent.click(confirmButton(next));
    await waitFor(() => expect(callsTo(ADD)).toHaveLength(2));
  });

  describe("while the window stays open", () => {
    beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
    afterEach(() => vi.useRealTimers());

    const afterAWhile = () =>
      act(() => vi.advanceTimersByTimeAsync(ASK_AGAIN_AFTER_MS + 1000));

    it("asks again by itself, and another amount needs a new look", async () => {
      await renderPage();
      const dialog = await openWindow();
      await within(dialog).findByTestId("exact-charge");
      await afterAWhile();
      await waitFor(() => expect(callsTo(PREVIEW)).toHaveLength(2));
      // The same amount: nothing to say.
      expect(await within(dialog).findByTestId("exact-charge")).toBeVisible();
      expect(within(dialog).queryByText(CHANGED)).toBeNull();
      expect(confirmButton(dialog)).toBeEnabled();

      answers[PREVIEW] = () =>
        Promise.resolve(
          amount({
            estimated_charge_today_usd: 6.5,
            amount_due_cents: 650,
            proration_date: 1797003600,
          }),
        );
      await afterAWhile();
      expect(await within(dialog).findByText(CHANGED)).toBeInTheDocument();
      expect(within(dialog).queryByTestId("exact-charge")).toBeNull();
      expect(confirmButton(dialog)).toBeDisabled();

      fireEvent.click(
        within(dialog).getByRole("button", { name: "Show the new amount" }),
      );
      expect(within(dialog).getByTestId("exact-charge")).toHaveTextContent(
        "Charged now$6.50",
      );
      expect(within(dialog).queryByText(CHANGED)).toBeNull();
      expect(within(dialog).getByRole("status")).toHaveFocus();
      fireEvent.click(confirmButton(dialog));
      await waitFor(() =>
        expect(callsTo(ADD)).toEqual([[ADD, agreedTo(650, 1797003600)]]),
      );
    });

    it("cannot be confirmed while it asks again, nor when that fails", async () => {
      await renderPage();
      const dialog = await openWindow();
      await within(dialog).findByTestId("exact-charge");

      let fail;
      answers[PREVIEW] = () =>
        new Promise((_resolve, reject) => {
          fail = () => reject({ statusCode: 503 });
        });
      await afterAWhile();
      expect(callsTo(PREVIEW)).toHaveLength(2);
      expect(confirmButton(dialog)).toBeDisabled();
      expect(within(dialog).queryByTestId("exact-charge")).toBeNull();

      await act(async () => fail());
      expect(
        await within(dialog).findByText(/The exact amount cannot be shown/),
      ).toBeInTheDocument();
      expect(within(dialog).queryByTestId("exact-charge")).toBeNull();
      expect(confirmButton(dialog)).toBeDisabled();
      // The window says it; no message beside it.
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });

    it("asks again when the person comes back to the tab later", async () => {
      await renderPage();
      const dialog = await openWindow();
      await within(dialog).findByTestId("exact-charge");
      const comeBack = () =>
        act(async () => {
          window.dispatchEvent(new Event("visibilitychange"));
        });
      await comeBack();
      expect(callsTo(PREVIEW)).toHaveLength(1);
      // A tab in the background keeps no time of its own.
      vi.setSystemTime(Date.now() + ASK_AGAIN_AFTER_MS);
      await comeBack();
      await waitFor(() => expect(callsTo(PREVIEW)).toHaveLength(2));
    });
  });

  it("does not show an earlier amount without a connection", async () => {
    await renderPage();
    let dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    answers[PREVIEW] = () => Promise.reject({ transportCode: "ERR_NETWORK" });
    onlineManager.setOnline(false);
    try {
      dialog = await openWindow();
      expect(
        await within(dialog).findByText(/The exact amount cannot be shown/),
      ).toBeInTheDocument();
      expect(within(dialog).queryByTestId("exact-charge")).toBeNull();
      expect(confirmButton(dialog)).toBeDisabled();
    } finally {
      onlineManager.setOnline(true);
    }
  });

  it("does not keep a yes for later when the connection is gone", async () => {
    await renderPage();
    const dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    answers[ADD] = () => Promise.reject({ transportCode: "ERR_NETWORK" });
    onlineManager.setOnline(false);
    try {
      fireEvent.click(confirmButton(dialog));
      expect(await within(dialog).findByText(NOT_KNOWN)).toBeInTheDocument();
    } finally {
      onlineManager.setOnline(true);
    }
    expect(callsTo(ADD)).toHaveLength(1);
  });

  it("tells the amount to a screen reader, and ties the button to it", async () => {
    let answer;
    answers[PREVIEW] = () =>
      new Promise((resolve) => {
        answer = () => resolve(amount());
      });
    await renderPage();
    const dialog = await openWindow();
    const region = within(dialog).getByRole("status");
    expect(region).toHaveTextContent("Asking for the exact amount");
    await act(async () => answer());
    // The same region: only a change in one that is there is read out.
    await waitFor(() => expect(region).toHaveTextContent("Charged now$4.56"));
    expect(confirmButton(dialog)).toHaveAccessibleDescription(
      /Charged now \$4\.56/,
    );
  });

  it("cannot be confirmed while the amount is still being asked for", async () => {
    answers[PREVIEW] = () => new Promise(() => {});
    await renderPage();
    const dialog = await openWindow();

    expect(
      await within(dialog).findByText("Asking for the exact amount"),
    ).toBeInTheDocument();
    expect(confirmButton(dialog)).toBeDisabled();
  });

  it.each([
    ["the server fails", () => Promise.reject({ statusCode: 503 })],
    [
      "the server does not know the question yet",
      () => Promise.reject({ statusCode: 404, result: "Not found." }),
    ],
    [
      "the amount is only the server's own estimate",
      () => Promise.resolve(amount({ preview_source: "local_estimate" })),
    ],
    [
      "there is no amount in the answer",
      () => Promise.resolve(amount({ estimated_charge_today_usd: null })),
    ],
    [
      "the answer cannot be sent back with the yes",
      () => Promise.resolve(amount({ proration_date: undefined })),
    ],
    [
      "the yes would send another amount than the one on the screen",
      () => Promise.resolve(amount({ amount_due_cents: 457 })),
    ],
    [
      "the amount is not in dollars",
      () => Promise.resolve(amount({ currency: "eur" })),
    ],
  ])("cannot be confirmed when %s", async (_case, answer) => {
    answers[PREVIEW] = answer;
    await renderPage();
    const dialog = await openWindow();

    expect(
      await within(dialog).findByText(/The exact amount cannot be shown/),
    ).toBeInTheDocument();
    expect(within(dialog).queryByTestId("exact-charge")).toBeNull();
    expect(confirmButton(dialog)).toBeDisabled();
    expect(callsTo(ADD)).toEqual([]);

    answers[PREVIEW] = () => Promise.resolve(amount());
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    await within(dialog).findByTestId("exact-charge");
    expect(confirmButton(dialog)).toBeEnabled();
  });

  it("gives the server's reason when the pack cannot be added", async () => {
    answers[PREVIEW] = () =>
      Promise.reject({
        statusCode: 400,
        result: "Your plan already has the Security Pack.",
      });
    await renderPage();
    const dialog = await openWindow();

    expect(
      await within(dialog).findByText(
        "Your plan already has the Security Pack.",
      ),
    ).toBeInTheDocument();
    expect(confirmButton(dialog)).toBeDisabled();
    // The window says it; no message beside it.
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("asks for the amount again each time the window opens", async () => {
    await renderPage();
    let dialog = await openWindow();
    await within(dialog).findByTestId("exact-charge");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    answers[PREVIEW] = () =>
      Promise.resolve(
        amount({ estimated_charge_today_usd: 1.23, amount_due_cents: 123 }),
      );
    dialog = await openWindow();
    await waitFor(() =>
      expect(within(dialog).getByTestId("exact-charge")).toHaveTextContent(
        "Charged now$1.23",
      ),
    );
    expect(callsTo(PREVIEW)).toHaveLength(2);
  });

  it("does not promise an amount for the Dedicated Warm Pool", async () => {
    await renderPage();
    const dialog = await openWindow("Add Dedicated Warm Pool");

    expect(dialog).toHaveTextContent(
      "Your saved payment method is charged as soon as you confirm.",
    );
    expect(dialog).not.toHaveTextContent(/shown by Stripe/);
    expect(callsTo(PREVIEW)).toEqual([]);
  });

  it("does not promise the amount for an upgrade that has no preview", async () => {
    answers[PLAN_PREVIEW] = () => Promise.reject({ statusCode: 501 });
    await renderPage("team");
    const dialog = await openWindow("Upgrade to Business");

    expect(
      await within(dialog).findByText(
        /If you have a saved payment method, it is charged as soon as you confirm/,
      ),
    ).toBeInTheDocument();
  });
});
