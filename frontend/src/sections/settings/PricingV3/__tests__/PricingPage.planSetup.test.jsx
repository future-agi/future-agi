import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import PricingPage from "../PricingPage";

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
const buy = async (name) => {
  mockPost.mockImplementation((url) =>
    Promise.resolve({
      data: {
        result: String(url).includes("preview")
          ? { estimated_charge_today_usd: 1, recurring_usd: 1 }
          : { checkout_url: "#card-page" },
      },
    }),
  );
  const { unmount } = await openPage("");
  fireEvent.click(upgradeTo(name));
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Confirm upgrade" }));
  await tick();
  expect(window.location.hash).toBe("#card-page");
  unmount();
  mockPut.mockClear();
};
const stillPending = (plan) => ({
  status: 202,
  data: { result: { status: "pending", plan } },
});
// The app reads the plans again when the person comes back to the tab.
const comeBackToTheTab = async () => {
  await act(() => client.refetchQueries({ queryKey: ["v2-plans-and-addons"] }));
  await tick();
};
const spendLimitMessages = () =>
  enqueueSnackbar.mock.calls.filter(([text]) =>
    /^Your monthly spend limit is now \$40\b.*Billing page\.$/.test(text),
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
    expect(notice()).toHaveTextContent("Please do not buy it again.");
    expect(upgradeTo("Team")).toBeDisabled();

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
    expect(upgradeTo("Team")).toBeDisabled();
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

    confirmation.reject({ statusCode: 503, result: "Try again later." });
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

  it("gives the buttons back after half an hour on a page that stayed open", async () => {
    await comeBackFromTheCardPage();
    confirmation.resolve(stillPending("team"));
    await tick(29 * 60_000);
    expect(notice()).toBeInTheDocument();
    expect(upgradeTo("Team")).toBeDisabled();

    await tick(2 * 60_000);
    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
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
    confirmation.reject({ statusCode: 503, result: "Try again later." });
    await tick();

    expect(notice()).not.toBeInTheDocument();
    expect(upgradeTo("Team")).toBeEnabled();
    expect(enqueueSnackbar).toHaveBeenCalledWith(expect.any(String), {
      variant: "error",
    });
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
