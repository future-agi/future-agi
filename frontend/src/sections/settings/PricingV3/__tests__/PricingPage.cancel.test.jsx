import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import PricingPage from "../PricingPage";
import { downgradeNotice } from "../planChange";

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
        reinstateAddon: "/usage/v2/reinstate-addon/",
        downgradeToFree: "/usage/v2/downgrade-to-free/",
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const PREVIEW_URL = "/usage/v2/plan/preview/";
const PLAN_CHANGE_URL = "/usage/v2/upgrade-to-payg/";
const OLD_DOWNGRADE_URL = "/usage/v2/downgrade-to-free/";
const REMOVE_ADDON_URL = "/usage/v2/remove-addon/";

// Test prices, not the real ones.
const PLANS = [
  { key: "developer", display_name: "Developer", rank: 0, monthly_usd: 0 },
  { key: "team", display_name: "Team", rank: 1, monthly_usd: 10 },
  { key: "business", display_name: "Business", rank: 2, monthly_usd: 20 },
  { key: "enterprise", display_name: "Enterprise", rank: 3, self_serve: false },
];
const SECURITY_PACK = {
  key: "security_pack",
  display_name: "Security Pack",
  platform_fee_monthly: 1,
  is_current: true,
  features: {},
};

const v2Reply = (plan, overrides = {}) => ({
  data: {
    result: {
      current_plan: plan,
      plan_v2: plan,
      billing_interval: "monthly",
      billing_period_end: "2027-11-01",
      pricing_v2: { plans: PLANS },
      tiers: PLANS.map((p) => ({
        key: p.key,
        display_name: p.display_name,
        platform_fee_monthly: p.monthly_usd || 0,
        is_current: p.key === plan,
        features: {},
      })),
      addons: [],
      ...overrides,
    },
  },
});

// An org on an older plan: the server still names a V2 plan beside it.
const oldReply = (plan) => {
  const item = (key, name) => ({
    key,
    display_name: name,
    platform_fee_monthly: 0,
    is_current: key === plan,
    features: {},
  });
  return {
    data: {
      result: {
        current_plan: plan,
        plan_v2: plan === "payg" ? "team" : "business",
        pricing_v2: { plans: PLANS },
        tiers: [item("free", "Developer"), item("payg", "Pay-as-you-go")],
        addons: [
          item("boost", "Boost"),
          item("scale", "Scale"),
          item("enterprise", "Enterprise"),
        ],
      },
    },
  };
};

const PREVIEW = {
  target_plan: "developer",
  target_plan_display_name: "Developer",
  direction: "downgrade",
  estimated_charge_today_usd: 0,
  recurring_usd: 0,
  effective_date: "2027-11-01",
  removed_addons: [],
  lost_features: [],
};
const SCHEDULED = {
  plan: "developer",
  action: "cancel_scheduled",
  cancel_at: Date.UTC(2027, 10, 1) / 1000,
};

const writes = () => mockPost.mock.calls.filter(([url]) => url !== PREVIEW_URL);

function replyWith(answer) {
  mockPost.mockImplementation((url) =>
    url === PREVIEW_URL
      ? Promise.resolve({ data: { result: PREVIEW } })
      : answer(),
  );
}

async function renderPlans(reply) {
  mockGet.mockResolvedValue(reply);
  // The app's own cache handler, so a second message for one failure shows.
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <PricingPage />
    </QueryClientProvider>,
  );
  await screen.findByText("Choose your tier");
}

async function switchToDeveloper() {
  fireEvent.click(screen.getByRole("button", { name: "Switch to Developer" }));
  await screen.findByTestId("downgrade-preview-details");
  fireEvent.click(screen.getByRole("button", { name: "Downgrade Plan" }));
}

const ENDING = v2Reply("team", {
  pending_cancel: true,
  cancel_at: "2027-11-01T00:00:00+00:00",
});

describe("leaving a paid plan", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    replyWith(() => Promise.resolve({ data: { result: SCHEDULED } }));
  });

  it.each([
    ["Team", v2Reply("team")],
    ["Business", v2Reply("business")],
    ["Team billed yearly", v2Reply("team", { billing_interval: "annual" })],
    [
      "Business with the Security Pack",
      v2Reply("business", { addons: [SECURITY_PACK] }),
    ],
  ])("cancels %s, and nothing but the plan", async (_name, reply) => {
    await renderPlans(reply);
    await switchToDeveloper();

    await waitFor(() =>
      expect(writes()).toEqual([[PLAN_CHANGE_URL, { plan: "developer" }]]),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Your plan stays active until Nov 1, 2027 and does not renew. You then move to Developer.",
        { variant: "info" },
      ),
    );
    expect(writes()).toHaveLength(1);
  });

  it("keeps the older Pay-as-you-go plan on its own call", async () => {
    replyWith(() => Promise.resolve({ data: { result: { plan: "free" } } }));
    await renderPlans(oldReply("payg"));
    await switchToDeveloper();

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Downgraded to Developer plan",
        { variant: "success" },
      ),
    );
    expect(writes()).toEqual([[OLD_DOWNGRADE_URL, {}]]);
  });

  it.each([
    ["boost", "Boost"],
    ["scale", "Scale"],
    ["enterprise", "Enterprise"],
  ])("still removes the older %s add-on first", async (addon, name) => {
    await renderPlans(oldReply(addon));
    fireEvent.click(
      screen.getByRole("button", { name: "Switch to Developer" }),
    );
    expect(await screen.findByText(`Remove ${name}?`)).toBeInTheDocument();
    expect(
      screen.getByTestId("addon-remove-timing-notice"),
    ).toHaveTextContent(/You then move to Pay-as-you-go/);
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));

    await waitFor(() =>
      expect(writes()).toEqual([[REMOVE_ADDON_URL, { plan: addon }]]),
    );
    expect(mockPost).not.toHaveBeenCalledWith(PREVIEW_URL, expect.anything());
  });

  it("gives the server's reason once when it refuses", async () => {
    const reason = "Plan changes are managed under your contract.";
    // src/utils/axios rejects with the reply body itself.
    replyWith(() =>
      Promise.reject({ statusCode: 400, status: false, result: reason }),
    );
    await renderPlans(v2Reply("team"));
    await switchToDeveloper();

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(enqueueSnackbar.mock.calls).toEqual([
      [reason, { variant: "error" }],
    ]);
  });

  it("does not claim a change the server did not make", () => {
    expect(downgradeNotice({ plan: "developer", action: "unchanged" })).toEqual(
      {
        message: "No active paid plan was found, so nothing was changed.",
        variant: "info",
      },
    );
  });

  it("shows when a cancelled plan ends and lets the customer keep it", async () => {
    mockPut.mockResolvedValue({ data: { result: { message: "ok" } } });
    await renderPlans(ENDING);

    expect(screen.getByTestId("pending-cancel-notice")).toHaveTextContent(
      "Your Team plan stays active until Nov 1, 2027 and does not renew. You then move to Developer.",
    );
    expect(screen.queryByText(/Renews/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Keep my plan" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Your plan stays active and renews as before.",
        { variant: "success" },
      ),
    );
    expect(mockPut.mock.calls).toEqual([["/usage/v2/reinstate-addon/"]]);
  });

  it("reads the plan again when the server refuses to keep it", async () => {
    // Somebody else kept the plan in another tab, or the answer got lost.
    mockPut.mockRejectedValue({
      statusCode: 400,
      status: false,
      result: "Nothing is scheduled to be cancelled.",
    });
    await renderPlans(ENDING);
    mockGet.mockResolvedValue(v2Reply("team"));

    fireEvent.click(screen.getByRole("button", { name: "Keep my plan" }));
    await waitFor(() =>
      expect(screen.queryByTestId("pending-cancel-notice")).toBeNull(),
    );
    expect(enqueueSnackbar.mock.calls).toEqual([
      ["Nothing is scheduled to be cancelled.", { variant: "error" }],
    ]);
    expect(screen.getByText(/Renews Nov 1, 2027/)).toBeInTheDocument();
  });

  it("reads the plan again when the answer to a cancellation gets lost", async () => {
    replyWith(() => Promise.reject(new Error("Network Error")));
    await renderPlans(v2Reply("team"));
    mockGet.mockResolvedValue(ENDING);
    await switchToDeveloper();

    expect(
      await screen.findByTestId("pending-cancel-notice"),
    ).toHaveTextContent(
      "Your Team plan stays active until Nov 1, 2027 and does not renew.",
    );
  });

  it("tells a customer with a contract too, whose current plan is not named", async () => {
    await renderPlans(
      v2Reply("team", {
        pending_cancel: true,
        cancel_at: "2027-11-01T00:00:00+00:00",
        custom_contract: { is_active: true, plan_change_locked: false },
      }),
    );
    expect(screen.getByTestId("pending-cancel-notice")).toHaveTextContent(
      "Your Team plan stays active until Nov 1, 2027 and does not renew.",
    );
    expect(
      screen.getByRole("button", { name: "Keep my plan" }),
    ).toBeInTheDocument();
  });

  it("does not offer to undo the end of a plan on its Security Pack", async () => {
    await renderPlans(
      v2Reply("business", {
        addons: [SECURITY_PACK],
        pending_cancel: true,
        cancel_at: "2027-11-01T00:00:00+00:00",
      }),
    );
    expect(screen.getByTestId("pending-cancel-notice")).toHaveTextContent(
      "Your add-ons stay on and are billed as before until that day.",
    );
    expect(screen.getByText("Ends with your plan")).toBeInTheDocument();
    expect(screen.queryByText("Cancelling")).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Reinstate add-on/ }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: /Remove add-on/ }),
    ).toBeInTheDocument();
  });

  it("shows the renewal, and no end, while the plan is not cancelled", async () => {
    await renderPlans(v2Reply("team"));
    expect(screen.getByText(/Renews Nov 1, 2027/)).toBeInTheDocument();
    expect(
      screen.queryByTestId("pending-cancel-notice"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Keep my plan" }),
    ).not.toBeInTheDocument();
  });
});
