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
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const DECLINED =
  "Your card was declined. Please check your card details or try another card.";

// Test prices, not the real ones.
const PLANS = [
  { key: "developer", display_name: "Developer", rank: 0, monthly_usd: 0 },
  { key: "team", display_name: "Team", rank: 1, monthly_usd: 10 },
  { key: "business", display_name: "Business", rank: 2, monthly_usd: 20 },
];

const onPlan = (plan) => ({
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
          features: {},
        },
      ],
    },
  },
});

// src/utils/axios rejects with the reply body itself and the status code.
const refusal = (statusCode, result) => ({ statusCode, status: false, result });

function answerWith(...answers) {
  const queue = [...answers];
  mockPost.mockImplementation((url) => {
    // Asked before a plan is changed, and before the Security Pack is added.
    if (String(url).includes("preview")) {
      return Promise.resolve({
        data: {
          result: {
            target_plan: "business",
            target_plan_display_name: "Business",
            direction: "upgrade",
            estimated_charge_today_usd: 5,
            preview_source: "stripe",
            amount_due_cents: 500,
            currency: "usd",
            proration_date: 1_760_000_000,
            recurring_usd: 20,
          },
        },
      });
    }
    return queue.shift()();
  });
}

async function renderPlans(plan) {
  mockGet.mockResolvedValue(onPlan(plan));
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

async function addSecurityPack() {
  fireEvent.click(await screen.findByText("Add Security Pack"));
  const confirm = await screen.findByRole("button", { name: /^Add for/ });
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
}

async function upgradeToBusiness() {
  fireEvent.click(screen.getByRole("button", { name: "Upgrade to Business" }));
  await screen.findByTestId("upgrade-proration-preview");
  fireEvent.click(screen.getByRole("button", { name: "Confirm upgrade" }));
}

async function expectCardNotice() {
  const notice = await screen.findByTestId("card-problem-notice");
  expect(notice).toHaveTextContent(DECLINED);
  // The page is hidden from roles until the window over it has closed.
  const link = await screen.findByRole("link", { name: "Open billing" });
  expect(link).toHaveAttribute("href", "/dashboard/settings/billing");
  expect(enqueueSnackbar).not.toHaveBeenCalled();
}

describe("a payment that does not go through", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", "/pricing");
  });

  it("names the declined card when an add-on is added", async () => {
    answerWith(() => Promise.reject(refusal(402, DECLINED)));
    await renderPlans("business");
    await addSecurityPack();
    await expectCardNotice();
  });

  it("names it when a plan is changed, and closes the window over it", async () => {
    answerWith(() => Promise.reject(refusal(402, DECLINED)));
    await renderPlans("team");
    await upgradeToBusiness();
    await expectCardNotice();
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Confirm upgrade" }),
      ).not.toBeInTheDocument(),
    );
  });

  it("names it on the way back from the payment page", async () => {
    window.history.replaceState(
      {},
      "",
      "/pricing?upgrade=success&session_id=cs_test",
    );
    mockPut.mockRejectedValue(refusal(402, DECLINED));
    await renderPlans("developer");
    await expectCardNotice();
  });

  it("gives any other reason once, without sending people to their card", async () => {
    const reason = "Your plan already has the Security Pack.";
    answerWith(() => Promise.reject(refusal(400, reason)));
    await renderPlans("business");
    await addSecurityPack();

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(enqueueSnackbar.mock.calls).toEqual([
      [reason, { variant: "error" }],
    ]);
    expect(screen.queryByTestId("card-problem-notice")).not.toBeInTheDocument();
  });

  it("takes the notice away on the next try", async () => {
    answerWith(
      () => Promise.reject(refusal(402, DECLINED)),
      () => Promise.resolve({ data: { result: { plan: "Business" } } }),
    );
    await renderPlans("business");
    await addSecurityPack();
    await expectCardNotice();
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: /^Add for/ }),
      ).not.toBeInTheDocument(),
    );

    await addSecurityPack();
    await waitFor(() =>
      expect(
        screen.queryByTestId("card-problem-notice"),
      ).not.toBeInTheDocument(),
    );
  });
});
