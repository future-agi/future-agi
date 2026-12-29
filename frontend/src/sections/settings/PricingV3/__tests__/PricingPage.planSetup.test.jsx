import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import PricingPage from "../PricingPage";
import { savePurchase } from "../planPurchase";

const { mockGet, mockPost, mockPut } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPut: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mockGet, put: mockPut, post: mockPost },
  endpoints: {
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const NAMES = { developer: "Developer", team: "Team", business: "Business" };

const plansOn = (plan, hardCapUsd = 10) => ({
  data: {
    result: {
      current_plan: plan,
      plan_v2: plan,
      hard_cap_usd: hardCapUsd,
      tiers: Object.entries(NAMES).map(([key, display_name]) => ({
        key,
        display_name,
        platform_fee_monthly: 0,
        is_current: key === plan,
        features: {},
      })),
      addons: [],
    },
  },
});

const deferred = () => {
  const d = {};
  d.promise = new Promise((resolve, reject) => {
    Object.assign(d, { resolve, reject });
  });
  return d;
};

const tick = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms));
const notice = () => screen.queryByTestId("plan-setup-notice");
const upgradeTo = (name) =>
  screen.getByRole("button", { name: `Upgrade to ${name}` });

let plans;
let confirmation;
let client;

const openPage = async (search) => {
  window.history.replaceState({}, "", `/pricing${search}`);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = render(
    <QueryClientProvider client={client}>
      <PricingPage />
    </QueryClientProvider>,
  );
  await tick();
  return page;
};
const comeBackFromTheCardPage = () =>
  openPage("?upgrade=success&session_id=cs_test_1");
const onChoosing = (answer) =>
  mockPost.mockImplementation((url) =>
    String(url).includes("preview")
      ? Promise.resolve({
          data: { result: { estimated_charge_today_usd: 1, recurring_usd: 1 } },
        })
      : answer(),
  );
const choose = async (name) => {
  fireEvent.click(upgradeTo(name));
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Confirm upgrade" }));
  await tick();
};
const buy = async (name, { yearly = false } = {}) => {
  onChoosing(() =>
    Promise.resolve({ data: { result: { checkout_url: "#card-page" } } }),
  );
  const { unmount } = await openPage("");
  if (yearly) fireEvent.click(yearlySwitch());
  await choose(name);
  expect(window.location.hash).toBe("#card-page");
  unmount();
  mockPut.mockClear();
  mockPost.mockClear();
};
const yearlySwitch = () =>
  within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox");
const bankAsks = {
  status: 200,
  data: {
    result: {
      plan: "team",
      action: "requires_action",
      requires_action: true,
      checkout_url: "#bank",
    },
  },
};
// How the shared client rejects: the reply itself with its status.
const wayToTheBank = () =>
  within(screen.getByTestId("bank-payment-notice"))
    .getByRole("link", { name: "Go to the payment", hidden: true })
    .getAttribute("href");
const refusal = (statusCode, message) => ({ statusCode, message });
const messages = () => enqueueSnackbar.mock.calls.map(([text]) => text);
const successMessages = () =>
  messages().filter((text) => text === "Plan upgraded successfully!");
const stillPending = (plan) => ({
  status: 202,
  data: { result: { status: "pending", plan } },
});
// The app reads the plans again when the person comes back to the tab.
const comeBackToTheTab = async () => {
  await act(() => client.refetchQueries({ queryKey: ["v2-plans-and-addons"] }));
  await tick();
};
const spendLimitMessages = (limit = 40) =>
  messages().filter((text) =>
    new RegExp(
      `^Your monthly spend limit is now \\$${limit}\\b.*Billing page\\.$`,
    ).test(text),
  );

describe("Plans page after the card page", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    plans = () => Promise.resolve(plansOn("developer"));
    confirmation = deferred();
    mockGet.mockImplementation((url) =>
      url === "/usage/v2/plans-and-addons/"
        ? plans()
        : Promise.resolve({ data: { result: null } }),
    );
    mockPut.mockReturnValue(confirmation.promise);
  });

  afterEach(() => {
    vi.useRealTimers();
    window.history.replaceState({}, "", "/");
    sessionStorage.clear();
  });

  it("says at once that the plan is being set up, and offers no second purchase", async () => {
    await comeBackFromTheCardPage();

    expect(notice()).toHaveTextContent(
      "Your card is saved. We are setting up your plan.",
    );
    // The card is only saved at this point, nothing has been charged yet.
    expect(notice()).not.toHaveTextContent(/paid|payment/i);
    expect(upgradeTo("Team")).toBeDisabled();
    expect(upgradeTo("Business")).toBeDisabled();
  });

  it("tells a colleague that a plan is being set up, and offers none meanwhile", async () => {
    const reply = plansOn("developer");
    reply.data.result.plan_being_set_up = {
      plan: "team",
      billing_interval: "monthly",
    };
    reply.data.result.pricing_v2 = {
      plans: [{ key: "team", display_name: "Team" }],
    };
    plans = () => Promise.resolve(reply);
    await openPage("");

    expect(notice()).toHaveTextContent("Team is being set up");
    expect(notice()).toHaveTextContent("Somebody in your organization");
    expect(upgradeTo("Team")).toBeDisabled();
    expect(upgradeTo("Business")).toBeDisabled();

    plans = () => Promise.resolve(plansOn("team"));
    await tick(15_000);

    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Business")).toBeEnabled();
  });

  it.each([
    [
      "no answer",
      new Error("Network Error"),
      "It is not known whether your plan was changed. Please check your plan here before you choose it again.",
    ],
    [
      "the server's own words",
      { statusCode: 503, result: "It is not known. Look again in a minute." },
      "It is not known. Look again in a minute.",
    ],
  ])(
    "does not call a change failed that can have gone through: %s",
    async (_name, error, says) => {
      onChoosing(() => Promise.reject(error));
      await openPage("");
      const reads = mockGet.mock.calls.length;

      await choose("Team");

      expect(messages()).toEqual([says]);
      await tick(1000); // the window fades out
      expect(screen.queryByText("Confirm upgrade")).not.toBeInTheDocument();
      expect(mockGet.mock.calls.length).toBeGreaterThan(reads);
    },
  );

  it("says so while the plans are still loading", async () => {
    plans = () => new Promise(() => {});
    await comeBackFromTheCardPage();

    expect(screen.queryByTestId("pricing-tiers")).not.toBeInTheDocument();
    expect(notice()).toBeInTheDocument();
  });

  it("keeps the line until the page shows the new plan", async () => {
    await comeBackFromTheCardPage();
    const reload = deferred();
    plans = () => reload.promise;
    confirmation.resolve({ status: 200, data: { result: { plan: "team" } } });
    await tick();
    expect(notice()).toBeInTheDocument();
    expect(upgradeTo("Team")).toBeDisabled();

    reload.resolve(plansOn("team"));
    await tick();
    expect(notice()).not.toBeInTheDocument();
    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(upgradeTo("Business")).toBeEnabled();
  });

  it.each(["team", "business"])(
    "waits for %s when the server needs more time",
    async (plan) => {
      await comeBackFromTheCardPage();
      confirmation.resolve(stillPending(plan));
      await tick(3000);
      expect(notice()).toBeInTheDocument();

      plans = () => Promise.resolve(plansOn(plan));
      await tick(2000);
      expect(notice()).not.toBeInTheDocument();
      expect(screen.getByText(`Current: ${NAMES[plan]}`)).toBeInTheDocument();
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Plan upgraded successfully!",
        { variant: "success" },
      );
    },
  );

  it("says what to do when the plan is still not there", async () => {
    await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick(60_000);

    expect(notice()).toHaveTextContent("Your plan is not ready yet");
    expect(notice()).toHaveTextContent(
      "You can also choose the same plan and billing period again.",
    );
    expect(notice()).toHaveTextContent("This does not buy it twice");
    expect(notice()).not.toHaveTextContent(/do not buy/i);
    expect(upgradeTo("Team")).toBeEnabled();

    // It keeps looking.
    plans = () => Promise.resolve(plansOn("team"));
    await tick(15_000);
    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Business")).toBeEnabled();
  });

  it("says that it takes longer also when the server never answers", async () => {
    await comeBackFromTheCardPage();
    await tick(60_000);

    expect(notice()).toHaveTextContent("Your plan is not ready yet");
  });

  it.each([
    [
      "the server is still busy",
      () => confirmation.resolve(stillPending("team")),
    ],
    ["the server has not answered", () => {}],
  ])(
    "says nothing beside the bought plan once the page shows it, while %s",
    async (_name, answer) => {
      await comeBackFromTheCardPage();
      answer();
      await tick(62_000);
      expect(notice()).toBeInTheDocument();

      plans = () => Promise.resolve(plansOn("team"));
      await comeBackToTheTab();
      expect(screen.getByText("Current: Team")).toBeInTheDocument();
      expect(notice()).not.toBeInTheDocument();
      expect(upgradeTo("Business")).toBeEnabled();
    },
  );

  it("still knows the purchase after a reload, and confirms it only once", async () => {
    const { unmount } = await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick();
    unmount();

    await openPage("");
    expect(notice()).toBeInTheDocument();
    expect(mockPut).toHaveBeenCalledTimes(1);

    plans = () => Promise.resolve(plansOn("team"));
    await tick(2000);
    expect(notice()).not.toBeInTheDocument();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Plan upgraded successfully!",
      {
        variant: "success",
      },
    );
    expect(sessionStorage.getItem("plan-purchase")).toBeNull();
  });

  it("knows a purchase only in its own organization, and for half an hour", async () => {
    sessionStorage.setItem("organizationId", "org-a");
    const first = await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick();
    first.unmount();

    sessionStorage.setItem("organizationId", "org-b");
    const other = await openPage("");
    expect(notice()).not.toBeInTheDocument();
    other.unmount();

    sessionStorage.setItem("organizationId", "org-a");
    vi.setSystemTime(Date.now() + 31 * 60_000);
    await openPage("");
    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
  });

  it("ends the line when the purchase fails while another page is open", async () => {
    const { unmount } = await comeBackFromTheCardPage();
    unmount();
    await openPage("");
    expect(notice()).toBeInTheDocument();

    confirmation.reject({ statusCode: 409, result: "It is over." });
    await tick(2000);
    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
  });

  it("says that the plan is there when it became ready while another page was open", async () => {
    const { unmount } = await comeBackFromTheCardPage();
    unmount();
    plans = () => Promise.resolve(plansOn("team"));
    confirmation.resolve({ status: 200, data: { result: { plan: "team" } } });
    await tick();
    await openPage("");

    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
    expect(
      enqueueSnackbar.mock.calls.filter(
        ([text]) => text === "Plan upgraded successfully!",
      ),
    ).toHaveLength(1);
  });

  it.each(["before the answer", "after the answer"])(
    "leaves the way to the bank open when it asks and the person comes back %s",
    async (when) => {
      const { unmount } = await comeBackFromTheCardPage();
      unmount();
      if (when === "before the answer") {
        await openPage("");
        expect(notice()).toBeInTheDocument();
      }
      confirmation.resolve({
        status: 200,
        data: {
          result: {
            plan: "team",
            action: "requires_action",
            requires_action: true,
            checkout_url: "#bank",
          },
        },
      });
      await tick(2000);
      if (when === "after the answer") await openPage("");

      expect(notice()).not.toBeInTheDocument();
      expect(upgradeTo("Team")).toBeEnabled();
    },
  );

  it("does not come back beside a later change of plan", async () => {
    const { unmount } = await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick();
    plans = () => Promise.resolve(plansOn("team"));
    await comeBackToTheTab();
    expect(notice()).not.toBeInTheDocument();

    plans = () => Promise.resolve(plansOn("business"));
    await comeBackToTheTab();
    await tick(20_000);
    expect(screen.getByText("Current: Business")).toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
    unmount();
    await openPage("");
    expect(notice()).not.toBeInTheDocument();
  });

  it.each([
    ["the server is still busy", () => stillPending("team")],
    ["the server never answers", () => null],
    [
      "the plans cannot be read any more",
      () => {
        plans = () => new Promise(() => {});
        return { status: 200, data: { result: { plan: "team" } } };
      },
      "Your new plan is active",
    ],
  ])(
    "gives the buttons back after a minute and ends the line after half an hour, while %s",
    async (_name, answer, text = "Your plan is not ready yet") => {
      await comeBackFromTheCardPage();
      const reply = answer();
      if (reply) confirmation.resolve(reply);
      await tick(61_000);
      expect(notice()).toHaveTextContent(text);
      expect(upgradeTo("Team")).toBeEnabled();

      await tick(28 * 60_000);
      expect(notice()).toBeInTheDocument();
      await tick(60_000);
      expect(notice()).not.toBeInTheDocument();
      expect(upgradeTo("Team")).toBeEnabled();

      // An answer that comes now does not bring the line back.
      confirmation.resolve(stillPending("team"));
      await tick(1000);
      expect(notice()).not.toBeInTheDocument();
    },
  );

  describe("when the plan was bought and changed again somewhere else", () => {
    const readTheAnswerElsewhere = async (answer) => {
      await buy("Team");
      const { unmount } = await comeBackFromTheCardPage();
      unmount();
      confirmation.resolve(answer);
      await tick();
    };
    const bought = { status: 200, data: { result: { plan: "team" } } };

    it.each([
      [
        "left before the answer",
        async () => {
          await readTheAnswerElsewhere(bought);
          return () => openPage("");
        },
      ],
      [
        "left while the server was busy",
        async () => {
          await readTheAnswerElsewhere(stillPending("team"));
          return () => openPage("");
        },
      ],
      [
        "open, between two looks",
        async () => {
          await buy("Team");
          await comeBackFromTheCardPage();
          confirmation.resolve(stillPending("team"));
          await tick(61_000);
          return () => tick(15_000);
        },
      ],
      [
        "open, without an answer",
        async () => {
          await buy("Team");
          await comeBackFromTheCardPage();
          return () => tick(61_000);
        },
      ],
    ])("does not wait beside a higher plan, page %s", async (_name, start) => {
      const goOn = await start();
      plans = () => Promise.resolve(plansOn("business", 50));
      await goOn();

      expect(screen.getByText("Current: Business")).toBeInTheDocument();
      expect(notice()).not.toBeInTheDocument();
      await tick(60_000);
      expect(notice()).not.toBeInTheDocument();
      // Business is not what this window has bought.
      expect(successMessages()).toHaveLength(0);
      expect(sessionStorage.getItem("plan-purchase")).toBeNull();
    });

    it("does not wait beside the plan from before once the server has said that it was bought", async () => {
      await readTheAnswerElsewhere(bought);
      await openPage("");

      expect(upgradeTo("Team")).toBeEnabled();
      expect(notice()).not.toBeInTheDocument();
      expect(successMessages()).toHaveLength(0);
    });

    it("still waits for a plan that is bought from another paid one", async () => {
      plans = () => Promise.resolve(plansOn("team"));
      await buy("Business");
      await comeBackFromTheCardPage();
      confirmation.resolve(stillPending("business"));
      await tick(20_000);
      expect(screen.getByText("Current: Team")).toBeInTheDocument();
      expect(notice()).toBeInTheDocument();

      plans = () => Promise.resolve(plansOn("business"));
      await tick(2000);
      expect(notice()).not.toBeInTheDocument();
      expect(successMessages()).toHaveLength(1);
    });
  });

  it("does not take the old billing period of the same plan for the bought one", async () => {
    const teamBilled = (interval) => () => {
      const reply = plansOn("team");
      reply.data.result.billing_interval = interval;
      return Promise.resolve(reply);
    };
    savePurchase({ plan: "team", interval: "annual", before: "team" });
    plans = teamBilled("monthly");
    await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick(10_000);
    expect(notice()).toBeInTheDocument();
    expect(successMessages()).toHaveLength(0);

    plans = teamBilled("annual");
    await tick(2000);
    expect(notice()).not.toBeInTheDocument();
    expect(successMessages()).toHaveLength(1);
  });

  it("does not take a plan that the server cannot read for the bought one", async () => {
    await buy("Team");
    await comeBackFromTheCardPage();
    plans = () => {
      const reply = plansOn("team");
      reply.data.result.plan_unavailable = true;
      return Promise.resolve(reply);
    };
    confirmation.resolve(stillPending("team"));
    await tick(10_000);
    expect(notice()).toBeInTheDocument();
    expect(successMessages()).toHaveLength(0);
  });

  it("does not take the last known plan for the end of a purchase", async () => {
    const lastKnown = (plan) => () => {
      const reply = plansOn(plan);
      reply.data.result.billing_data_unread = true;
      return Promise.resolve(reply);
    };
    await buy("Team");
    plans = lastKnown("developer");
    await comeBackFromTheCardPage();
    confirmation.resolve({ status: 200, data: { result: { plan: "team" } } });
    await tick(5_000);
    // Read again after a reload: the server has said that the plan was changed.
    savePurchase({
      plan: "team",
      before: "developer",
      since: Date.now(),
      isDone: true,
    });
    cleanup();
    await openPage("");
    await tick(5_000);
    expect(notice()).toBeInTheDocument();

    plans = () => Promise.resolve(plansOn("team"));
    await tick(5_000);
    expect(notice()).not.toBeInTheDocument();
  });

  it("says from the first picture on that it takes longer when the page is opened late", async () => {
    const { unmount } = await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick(120_000);
    unmount();

    const page = openPage("");
    const firstPicture = notice().textContent;
    await page;
    expect(firstPicture).toContain("Your plan is not ready yet");
  });

  // The payment provider's notice was at work when the page asked, and it ended
  // without a plan. The list of the plans cannot say that.
  describe("when the purchase ended at the bank or the card and the page did not hear it", () => {
    const answers = {
      "the server was busy": async () => {
        await comeBackFromTheCardPage();
        await tick(13_000);
        confirmation.resolve(stillPending("team"));
        await tick(2000);
      },
      "the server was busy and the page was left": async () => {
        const { unmount } = await comeBackFromTheCardPage();
        unmount();
        await openPage("");
        await tick(13_000);
        confirmation.resolve(stillPending("team"));
        await tick(2000);
      },
      "the answer got lost with a reload": async () => {
        const { unmount } = await comeBackFromTheCardPage();
        unmount();
        await openPage("");
        await tick(61_000);
      },
      "no answer comes": async () => {
        await comeBackFromTheCardPage();
        await tick(61_000);
      },
    };

    it.each(Object.keys(answers))(
      "leaves the way to the bank open, %s",
      async (name) => {
        await buy("Team");
        await answers[name]();
        expect(notice()).toBeInTheDocument();

        onChoosing(() => Promise.resolve(bankAsks));
        await choose("Team");
        expect(wayToTheBank()).toBe("#bank");
      },
    );

    const declined = [402, "Your card was declined."];
    const busy = [
      409,
      "Another billing change is in progress. Try again shortly.",
    ];
    it.each([
      ["the card was refused", "Team", declined, false],
      ["the card was refused for another plan", "Business", declined, true],
      ["the server is still at work", "Team", busy, true],
    ])(
      "says why when %s",
      async (_name, plan, [status, message], isWaiting) => {
        await buy("Team");
        await answers["the server was busy"]();

        onChoosing(() => Promise.reject(refusal(status, message)));
        await choose(plan);
        const said = [...messages(), document.body.textContent].join(" ");
        expect(said).toContain(message);
        expect(Boolean(notice())).toBe(isWaiting);
      },
    );

    const plansWithYearlyPrices = () => {
      const reply = plansOn("developer");
      // Invented amounts: the switch shows only when a year costs less.
      reply.data.result.pricing_v2 = {
        plans: Object.entries(NAMES).map(([key, display_name], rank) => ({
          key,
          display_name,
          rank,
          monthly_usd: rank,
          annual_usd: rank * 10,
        })),
      };
      return Promise.resolve(reply);
    };

    it.each(["", "?upgrade=cancelled"])(
      "keeps the billing period after going back from the card page (%s)",
      async (search) => {
        plans = plansWithYearlyPrices;
        await buy("Team", { yearly: true });
        await openPage(search);
        expect(notice()).not.toBeInTheDocument();
        expect(yearlySwitch()).toBeChecked();
      },
    );

    it("keeps the monthly payment that a customer who pays by the year has chosen", async () => {
      plans = async () => {
        const reply = await plansWithYearlyPrices();
        Object.assign(reply.data.result, plansOn("team").data.result, {
          billing_interval: "annual",
          plan_minimum_usd: 1,
        });
        return reply;
      };
      const { unmount } = await openPage("");
      expect(yearlySwitch()).toBeChecked();
      unmount();
      savePurchase({ plan: "business", interval: "monthly", before: "team" });

      await openPage("?upgrade=cancelled");
      expect(yearlySwitch()).not.toBeChecked();
    });

    it("asks for the billing period that was bought, also after a reload", async () => {
      plans = plansWithYearlyPrices;
      await buy("Team", { yearly: true });
      const { unmount } = await comeBackFromTheCardPage();
      unmount();
      await openPage("");
      await tick(61_000);
      expect(yearlySwitch()).toBeChecked();

      onChoosing(() => Promise.resolve(bankAsks));
      await choose("Team");
      expect(mockPost.mock.calls.map(([, body]) => body)).toEqual([
        { plan: "team", billing_interval: "annual" },
        { plan: "team", billing_interval: "annual" },
      ]);
    });

    it("keeps the billing period that was chosen last, also when the page is opened again", async () => {
      plans = plansWithYearlyPrices;
      await buy("Team", { yearly: true });
      const { unmount } = await openPage("");
      expect(yearlySwitch()).toBeChecked();
      fireEvent.click(yearlySwitch());
      unmount();

      await openPage("");
      expect(yearlySwitch()).not.toBeChecked();
    });

    it("leaves the yearly switch off when it was moved while the plan is set up", async () => {
      plans = plansWithYearlyPrices;
      await buy("Team", { yearly: true });
      const { unmount } = await comeBackFromTheCardPage();
      expect(yearlySwitch()).toBeChecked();
      fireEvent.click(yearlySwitch());
      confirmation.resolve(stillPending("team"));
      await tick();
      unmount();

      await openPage("");
      expect(yearlySwitch()).not.toBeChecked();
    });

    it("keeps the billing period when the bank asks in the first answer", async () => {
      plans = plansWithYearlyPrices;
      await buy("Team", { yearly: true });
      const { unmount } = await comeBackFromTheCardPage();
      confirmation.resolve(bankAsks);
      await tick();
      unmount();

      await openPage("");
      expect(notice()).not.toBeInTheDocument();
      expect(yearlySwitch()).toBeChecked();
    });

    // The browser keeps the page that is left and shows it again as it was.
    it.each(["Team", "Business"])(
      "offers the plans again after going back from the card page or the bank for %s",
      async (name) => {
        await buy("Team");
        mockPut.mockResolvedValue(stillPending("team"));
        const { unmount } = await comeBackFromTheCardPage();
        await tick(70_000);
        unmount();

        await openPage("");
        await tick(5_000);
        onChoosing(() =>
          Promise.resolve({ data: { result: { checkout_url: "#bank" } } }),
        );
        await choose(name);
        expect(window.location.hash).toBe("#bank");

        await tick(90_000);
        expect(notice()).not.toBeInTheDocument();
        // The window of the choice is still open in front of them.
        fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
        await tick(500);
        expect(upgradeTo("Team")).toBeEnabled();
        expect(upgradeTo("Business")).toBeEnabled();
      },
    );

    it("stops waiting for the first plan when another one is chosen", async () => {
      await buy("Team");
      await answers["the server was busy"]();

      onChoosing(() =>
        Promise.resolve({ data: { result: { plan: "business" } } }),
      );
      plans = () => Promise.resolve(plansOn("business"));
      await choose("Business");
      expect(screen.getByText("Current: Business")).toBeInTheDocument();
      expect(notice()).not.toBeInTheDocument();

      await tick(60_000);
      expect(notice()).not.toBeInTheDocument();
      expect(successMessages()).toHaveLength(0);
    });
  });

  it.each([
    ["with the plan", { status: 200, data: { result: { plan: "team" } } }],
    ["that it is still busy", stillPending("team")],
    ["with an error", null],
  ])(
    "finds the plan although the answer is late, and says it once when the server then answers %s",
    async (_name, reply) => {
      await buy("Team");
      await comeBackFromTheCardPage();
      await tick(50_000);
      plans = () => Promise.resolve(plansOn("team", 40));
      await tick(11_000);
      expect(screen.getByText("Current: Team")).toBeInTheDocument();
      expect(notice()).not.toBeInTheDocument();
      expect(successMessages()).toHaveLength(1);
      expect(spendLimitMessages()).toHaveLength(1);

      if (reply) confirmation.resolve(reply);
      else confirmation.reject(refusal(503, "Try again later."));
      await tick(60_000);
      expect(messages()).toHaveLength(2);
      expect(notice()).not.toBeInTheDocument();
      expect(window.location.search).toBe("");
    },
  );

  it("says it once when the answer comes while the page is looking", async () => {
    await buy("Team");
    await comeBackFromTheCardPage();
    const reading = deferred();
    plans = () => reading.promise;
    await tick(61_000);
    confirmation.resolve({ status: 200, data: { result: { plan: "team" } } });
    await tick();
    plans = () => Promise.resolve(plansOn("team"));
    reading.resolve(plansOn("team"));
    await tick(30_000);

    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(successMessages()).toHaveLength(1);
  });

  it("ends the line at once when the bank asks, also when the plans are slow", async () => {
    await comeBackFromTheCardPage();
    plans = () => new Promise(() => {});
    confirmation.resolve(bankAsks);
    await tick();

    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
  });

  it("does not take the own purchase at the bank for one of a colleague", async () => {
    // Read while the server was at work on the purchase.
    plans = () => {
      const reply = plansOn("developer");
      reply.data.result.plan_being_set_up = { plan: "team" };
      return Promise.resolve(reply);
    };
    savePurchase({ plan: "team", before: "developer" });
    await comeBackFromTheCardPage();
    confirmation.resolve(bankAsks);
    await tick();

    expect(wayToTheBank()).toBe("#bank");
    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
  });

  it("keeps the way to the bank when the page was left before the answer", async () => {
    await buy("Team");
    const { unmount } = await comeBackFromTheCardPage();
    unmount();
    confirmation.resolve(bankAsks);
    await tick();

    await openPage("");
    expect(wayToTheBank()).toBe("#bank");
  });

  it("does not claim an upgrade or a charge when the plan was there already", async () => {
    await buy("Team");
    await comeBackFromTheCardPage();
    plans = () => Promise.resolve(plansOn("team"));
    confirmation.resolve({
      status: 200,
      data: { result: { action: "unchanged", plan: "team" } },
    });
    await tick();

    expect(messages()).toEqual(["Your company has this plan now."]);
  });

  it("counts from the first return when the return address is loaded again", async () => {
    const first = await comeBackFromTheCardPage();
    await tick(20 * 60_000);
    first.unmount();
    await comeBackFromTheCardPage();
    await tick(1000);
    expect(notice()).toHaveTextContent("Your plan is not ready yet");

    await tick(10 * 60_000);
    expect(notice()).not.toBeInTheDocument();
  });

  it("takes any paid plan when it does not know which one was bought", async () => {
    const { unmount } = await comeBackFromTheCardPage();
    unmount();
    await openPage("");
    expect(notice()).toBeInTheDocument();

    plans = () => Promise.resolve(plansOn("business"));
    await tick(2000);
    expect(screen.getByText("Current: Business")).toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
    expect(successMessages()).toHaveLength(1);
  });

  it("does not take the paid plan from before for the bought one", async () => {
    plans = () => Promise.resolve(plansOn("team"));
    const { unmount } = await comeBackFromTheCardPage();
    await tick(62_000);
    unmount();
    await openPage("");
    await tick(62_000);

    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
    expect(successMessages()).toHaveLength(0);
  });

  it("does not wait for a plan whose card page was left long ago", async () => {
    await buy("Business");
    vi.setSystemTime(Date.now() + 31 * 60_000);
    plans = () => Promise.resolve(plansOn("team"));
    await comeBackFromTheCardPage();

    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
  });

  it("says so also while the plans cannot be loaded", async () => {
    plans = () => {
      const reply = plansOn("developer");
      reply.data.result.plan_unavailable = true;
      return Promise.resolve(reply);
    };
    await comeBackFromTheCardPage();

    expect(screen.getByText("Plans couldn't be loaded")).toBeInTheDocument();
    expect(notice()).toBeInTheDocument();
  });

  it("waits for the plan that was chosen, not for any paid one", async () => {
    plans = () => Promise.resolve(plansOn("team"));
    await buy("Business");
    await comeBackFromTheCardPage();

    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(notice()).toBeInTheDocument();
    expect(upgradeTo("Business")).toBeDisabled();
  });

  it.each([
    ["at once", { status: 200, data: { result: { action: "unchanged" } } }],
    ["later", stillPending("team")],
  ])(
    "names a new spend limit that the reply leaves out, plan ready %s",
    async (_name, reply) => {
      await buy("Team");
      await comeBackFromTheCardPage();
      plans = () => Promise.resolve(plansOn("team", 40));
      confirmation.resolve(reply);
      await tick(3000);

      expect(notice()).not.toBeInTheDocument();
      expect(spendLimitMessages()).toHaveLength(1);
    },
  );

  it.each([
    ["the page stayed open", () => {}],
    [
      "the page was left meanwhile",
      async (page) => {
        page.unmount();
        await openPage("");
      },
    ],
  ])(
    "names a new spend limit that is set a moment after the plan, %s",
    async (_name, leave) => {
      await buy("Team");
      const page = await comeBackFromTheCardPage();
      confirmation.resolve(stillPending("team"));
      await tick();
      await leave(page);

      plans = () => Promise.resolve(plansOn("team", 10));
      await tick(2000);
      expect(screen.getByText("Current: Team")).toBeInTheDocument();
      expect(spendLimitMessages()).toHaveLength(0);

      plans = () => Promise.resolve(plansOn("team", 40));
      await tick(6000);
      expect(spendLimitMessages()).toHaveLength(1);
    },
  );

  it("does not name a limit that the person set while the plan was set up", async () => {
    await buy("Team");
    const { unmount } = await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick();
    unmount();
    plans = () => Promise.resolve(plansOn("developer", 25));
    await openPage("");
    await tick(1000);

    plans = () => Promise.resolve(plansOn("team", 25));
    await tick(10_000);
    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(spendLimitMessages(25)).toHaveLength(0);
  });

  it("names a limit once when the next plan is chosen right away", async () => {
    await buy("Team");
    await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    plans = () => Promise.resolve(plansOn("team", 10));
    await tick(2000);
    expect(screen.getByText("Current: Team")).toBeInTheDocument();

    onChoosing(() =>
      Promise.resolve({
        data: {
          result: {
            plan: "business",
            spend_limit: { hard_cap_usd: 40, applied_default: true },
          },
        },
      }),
    );
    plans = () => Promise.resolve(plansOn("business", 40));
    await choose("Business");
    await tick(10_000);
    expect(spendLimitMessages()).toHaveLength(1);
  });

  it("says nothing about a spend limit that stays after a purchase", async () => {
    plans = () => Promise.resolve(plansOn("developer", 40));
    await buy("Team");
    await comeBackFromTheCardPage();
    plans = () => Promise.resolve(plansOn("team", 40));
    confirmation.resolve({ status: 200, data: { result: {} } });
    await tick(3000);

    expect(screen.getByText("Current: Team")).toBeInTheDocument();
    expect(spendLimitMessages()).toHaveLength(0);
  });

  it("forgets a purchase that was cancelled on the card page", async () => {
    await buy("Team");
    await openPage("?upgrade=cancelled");

    expect(notice()).not.toBeInTheDocument();
    expect(sessionStorage.getItem("plan-purchase")).toBeNull();
  });

  it("gives the buttons back at once when the purchase failed", async () => {
    await comeBackFromTheCardPage();
    plans = () => new Promise(() => {});
    confirmation.reject({ statusCode: 409, result: "It is over." });
    await tick();

    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
    expect(enqueueSnackbar).toHaveBeenCalledWith("It is over.", {
      variant: "error",
    });
  });

  it.each([
    ["the connection breaks", new Error("Network Error")],
    ["the server fails", { statusCode: 502 }],
  ])(
    "goes on waiting when %s, because the plan can still come",
    async (_name, fault) => {
      await buy("Team");
      const { unmount } = await comeBackFromTheCardPage();
      confirmation.reject(fault);
      await tick(1000);
      expect(messages()).toEqual([]);
      expect(notice()).toHaveTextContent("We are setting up your plan");
      expect(upgradeTo("Team")).toBeEnabled();

      unmount();
      await openPage("");
      expect(notice()).toBeInTheDocument();
      plans = () => Promise.resolve(plansOn("team"));
      await tick(2000);
      expect(screen.getByText("Current: Team")).toBeInTheDocument();
      expect(notice()).not.toBeInTheDocument();
      expect(successMessages()).toHaveLength(1);
      expect(mockPut).toHaveBeenCalledTimes(1);
    },
  );

  it("does not confirm a purchase again after the page has found the plan", async () => {
    await buy("Team");
    const { unmount } = await comeBackFromTheCardPage();
    plans = () => Promise.resolve(plansOn("team"));
    await tick(61_000);
    expect(screen.getByText("Current: Team")).toBeInTheDocument();

    expect(window.location.search).toBe("");
    unmount();
  });

  it.each([
    ["a new default", { hard_cap_usd: 40, applied_default: true }, 1],
    ["a limit the customer chose", { hard_cap_usd: 40 }, 0],
    ["no limit in the reply", undefined, 0],
  ])("names the spend limit only for %s", async (_name, limit, times) => {
    await comeBackFromTheCardPage();
    confirmation.resolve({
      status: 200,
      data: { result: { plan: "team", spend_limit: limit } },
    });
    await tick();

    expect(spendLimitMessages()).toHaveLength(times);
  });

  it.each(["", "?upgrade=cancelled"])(
    "shows no line when nothing was bought (%s)",
    async (search) => {
      await openPage(search);

      expect(notice()).not.toBeInTheDocument();
      expect(upgradeTo("Team")).toBeEnabled();
    },
  );
});
