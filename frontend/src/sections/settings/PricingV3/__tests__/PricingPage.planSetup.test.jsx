import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { act, render, screen } from "src/utils/test-utils";
import PricingPage from "../PricingPage";

const { mockGet, mockPut } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPut: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mockGet, put: mockPut, post: vi.fn() },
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

const plansOn = (plan) => ({
  data: {
    result: {
      current_plan: plan,
      plan_v2: plan,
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

const openPage = async (search) => {
  window.history.replaceState({}, "", `/pricing${search}`);
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PricingPage />
    </QueryClientProvider>,
  );
  await tick();
};
const comeBackFromTheCardPage = () =>
  openPage("?upgrade=success&session_id=cs_test_1");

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
      confirmation.resolve({
        status: 202,
        data: { result: { status: "pending", plan } },
      });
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
    confirmation.resolve({
      status: 202,
      data: { result: { status: "pending", plan: "team" } },
    });
    await tick(60_000);

    expect(notice()).toHaveTextContent("Your plan is not ready yet");
    expect(notice()).toHaveTextContent("Please do not buy it again.");
    expect(upgradeTo("Team")).toBeDisabled();
  });

  it("gives the buttons back at once when the purchase failed", async () => {
    await comeBackFromTheCardPage();
    plans = () => new Promise(() => {});
    confirmation.reject({ statusCode: 402, result: "Your card was declined." });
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

    const said = enqueueSnackbar.mock.calls.filter(([text]) =>
      /^Your monthly spend limit is now \$40\b.*Billing page\.$/.test(text),
    );
    expect(said).toHaveLength(times);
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
